"""A Mac's foreground for one run: another Mac's taken by queuekeeper, this Mac's only within the owner's window.

Another Mac is used only for file serving and build hosting, not as a workstation, so a run takes
its whole foreground, screen, keyboard, pointer, focus and speech, without asking the owner (owner's
decisions, 2026-10-30 and 2026-11-06, historical issue 207). queuekeeper takes it for a run as admission takes
a slot: it waits while another run holds another Mac's mac-foreground entry, reserves the entry,
which records no approval, runs the work with
QUEUEKEEPER_DEVICE_OWNER naming the reservation, so that drivers' `devices check` passes, and releases it.
This Mac is the owner's workstation. Its foreground needs a window the owner agreed beforehand, which
the session reserves itself, and queuekeeper never sends
foreground work to it.

Which Mac is which is each Mac's own setting, `takes.foreground` in its mac-settings.json, which
`qk farm foreground NAME` writes (reservations.takes_foreground; the owner's decision, 2026-11-17,
vocaro/queuekeeper#211): a Mac whose settings say it takes foreground work has it taken for a run, and any
other is a workstation. Until then a Mac was told by its device record deferring physical devices to another
Mac's, which every run sent there makes it do (offload_host.defer_devices).
"""
import contextlib
from datetime import datetime, timedelta, timezone
import os
import subprocess
import sys
import time
import warnings

from . import opened_apps, readiness, reservations
from queuekeeper import lane_wait, offload_host, processes, resources
from queuekeeper.config import TOOLKIT_ROOT

# Seconds between looks at another Mac's mac-foreground entry while another run holds it.
POLL = 10
# Seconds a run is expected to hold the foreground when its lane names no timeout. A deadline releases
# nothing: the run releases the entry when its work ends, however long that takes.
EXPECTED = 3 * 3600
# Tries at moving the expected release as the run is admitted, each after another change to the entry (admitted).
ADMITTED_TRIES = 5
# Seconds one foreground hold may be expected to last before admission warns, unless the run gives a reason
# (vocaro/queuekeeper#498): a hold starves every other foreground run of that Mac, so a long one should say why. A
# warning, not a refusal, which would break the recipes projects already have.
MAX_HOLD = 3600
# Seconds a waiter keeps looking once the holder's expected release falls after its own deadline, in case the holder
# releases early, before it ends with nothing run (vocaro/queuekeeper#95). A holder already ending its run
# releases within about this long: its command has up to processes.FOREGROUND_KILL_AFTER, 120 s, between SIGTERM and
# SIGKILL, and its VoiceOver restoration settles after that. An early release past it is no likelier in the next few
# minutes than in any others of the holder's window, so a longer grace would only spend the waiter's time.
GRACE = 180
# Each (owner, record=, said=, **options) -> a context held for the run while it holds the foreground: what an
# plugin that builds on this one saves before the run and puts back after it, as the Apple plugin does
# VoiceOver's state. options are slot's own, passed on. A guard that could not put back what it changed raises
# an error whose `restored` is False, and the foreground then stays held until it is recovered (recover).
GUARDS = []
# Each (entry) -> why it cannot put back what entry's run recorded it changed, or None, paired with
# (entry, *, record, check, said) -> what it put back and verified, as a list of sentences, raising when it cannot:
# what a plugin that guards a run (GUARDS) puts back for a run whose process is gone, as the Apple plugin does
# VoiceOver's state. check() refuses unless the entry is still the one recover claimed; call it before every query
# and key.
RECOVERIES = []


def farm_mac(record=None):
    """Whether this Mac's foreground is queuekeeper's to take for a run: its own settings say it takes foreground
    work, on whichever Mac that is (reservations.takes_foreground; the owner's decision, 2026-11-17,
    vocaro/queuekeeper#211). record is no longer read: until then a Mac was one when its device record deferred
    physical devices to another Mac's."""
    return reservations.takes_foreground()


def second_mac(record=None):
    """farm_mac's name until 2026-11-16, kept until 2027-02-16 so that the projects' drivers and tests still calling
    or patching it keep working until they change (vocaro/queuekeeper#103, #213)."""
    warnings.warn("queuekeeper_mac_desktop.foreground.second_mac is now farm_mac; call that instead. The old name "
                  "stays until 2027-02-16 (vocaro/queuekeeper#103).", DeprecationWarning, stacklevel=2)
    return farm_mac(record)


def overrun(due, now=None):
    """Seconds a holder has run past its expected release, due as ISO 8601 text; None when it has not, or due is
    no time with a zone (vocaro/queuekeeper#498)."""
    deadline = reservations.moment(due)
    if deadline is None: return None
    late = ((now or datetime.now(timezone.utc)) - deadline).total_seconds()
    return late if late > 0 else None


def duration(seconds):
    """Seconds as hours and minutes, or minutes, for a sentence."""
    minutes = round(seconds / 60)
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"


def long_hold(expected, reason=None):
    """The warning for a hold expected to last over MAX_HOLD seconds without a reason, else None."""
    if expected is None or expected <= MAX_HOLD or reason: return None
    return (f"queuekeeper: warning: this run may hold the foreground for up to {duration(expected)}, over the "
            f"{duration(MAX_HOLD)} one hold is meant to take, and every other foreground run on this Mac waits "
            "behind it. Do work that never uses the screen, such as builds, before taking it, or lower its limit "
            "(--time-limit, or a lane's timeout), or give the reason (--hold-reason TEXT, or a lane's holdReason in "
            "queuekeeper.json) (vocaro/queuekeeper#498)")


def unused(held):
    """The warning for a run that held the foreground over MAX_HOLD seconds and opened no app, else None. It is a
    sign, not proof: a run can use an app already running, but one that opened none held the screen through work
    that probably never needed it (vocaro/queuekeeper#498)."""
    if held <= MAX_HOLD: return None
    return (f"queuekeeper: warning: this run held the foreground for {duration(held)}, over the {duration(MAX_HOLD)} "
            "one hold is meant to take, and opened no app that Queuekeeper saw, so most of it probably never used the "
            "screen. Run work such as builds outside the hold (without --foreground) and take it only for the part "
            "that needs the screen (vocaro/queuekeeper#498)")


def front():
    """The application in front, by LaunchServices' ASN and name, or None when it cannot be read."""
    try:
        asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True, timeout=10).stdout.strip()
        if not asn: return None
        found = subprocess.run(["lsappinfo", "info", "-only", "name", asn], capture_output=True, text=True,
                               timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    name = found.split('"')[1] if found.count('"') >= 2 else "?"
    return f"{name} ({asn})"


def problems():
    """readiness.py's judgment of this Mac, as (problem, fix) pairs; none when it is ready."""
    # A core from before readiness.py observes and judges in one (offload_host.foreground_problems).
    older = getattr(offload_host, "foreground_problems", None)
    found = older() if older else readiness.problems(offload_host.foreground_observations())
    return [tuple(item) for item in found]


def refusal(found):
    lines = [f"- {problem}: {fix}" for problem, fix in found]
    return reservations.Refused(f"{offload_host.mac_name()}'s foreground is not ready for work started over SSH, and setting it up is "
                           "the owner's:\n" + "\n".join(lines))


def recover(entry, *, record, said):
    """Recover another Mac's mac-foreground entry, left orphaned or uncertain by a run of slot's whose process is
    gone, by itself: None once it is released, or why it is left for attended recovery, having changed nothing
    unless the reason says what it tried (vocaro/queuekeeper#496; the owner's decisions, 2026-11-19, "make it
    automatic wherever possible", vocaro/queuekeeper#230, and 2026-12-09, "QK should be designed to auto-diagnose
    and auto-recover").

    What attended recovery protected is kept: the lease is released only once the run's work is proven stopped
    (reservations.abandoned), so that no two runs drive the screen at once; and only once what the run changed is
    put back to what it recorded at its start and seen to hold, so that the next run does not take a state the run
    left as its own baseline and keep it. Each plugin's recovery (RECOVERIES) first says whether it can put back
    what it recorded; the entry is then claimed, at its revision, and each puts its state back under that claim. Then
    the apps the run opened are quit, as the run's own release would have, and the entry is released with the
    evidence. A step that fails is recorded on the entry, which nothing then recovers by itself again."""
    key, revision = reservations.FOREGROUND, entry.get("revision", 0)
    problem = reservations.abandoned(entry)
    if problem is None and entry.get("uncertain") and not RECOVERIES:
        problem = "its uncertainty is a restoration that no plugin loaded here can put back"
    for check, _restore in RECOVERIES:
        problem = problem or check(entry)
    if problem: return problem
    by = f"queuekeeper {os.getpid()} on {offload_host.mac_name()}, recovering by itself"
    try:
        claimed = record.claim_recovery(key, revision=revision, by=by)
    except reservations.Refused as error:
        return f"it changed as its recovery began: {error}"
    claim = claimed["automaticRecovery"]

    def held():
        current = record.entry(key)
        if current is None or (current.get("revision"), current.get("automaticRecovery")) != (claimed["revision"], claim):
            raise reservations.Refused("the foreground entry changed during its automatic recovery")
        return current
    said(f"queuekeeper: {offload_host.mac_name()}'s {key} was left {reservations.condition(entry)} by "
         f"{entry.get('ownerChatID')} for {entry.get('purpose')}, whose work has stopped; recovering it by itself")
    evidence = [f"the run's process {entry.get('hostProcessIdentifier')} had ended, no process it recorded ran, and "
                "no process carried its lease"]
    try:
        for _check, restore in RECOVERIES:
            evidence += restore(claimed, record=record, check=held, said=said)
        held()
        evidence.append(_settle_apps(claimed, said=said))
        held()
        record.recover(key, by=by, revision=claimed["revision"], verified="; ".join(evidence))
    except Exception as error:  # every failure is recorded and leaves the entry for attended recovery
        try: record.recovery_failed(key, revision=claimed["revision"], reason=str(error))
        except (reservations.Refused, OSError, TimeoutError): pass
        said(f"queuekeeper: could not recover {key} by itself: {error}")
        return f"its automatic recovery failed: {error}"
    said(f"queuekeeper: recovered {offload_host.mac_name()}'s {key} by itself: {'; '.join(evidence)}")
    return None


def _settle_apps(entry, *, said):
    """Quit the apps entry's run opened, as its release would have, from what it recorded at its start (runApps)."""
    started = entry.get("runApps")
    if not isinstance(started, dict) or not isinstance(started.get("before"), list):
        return "the run recorded no apps at its start, so no app was quit"
    settled = opened_apps.settle(started["before"], started.get("checkout"), said=said,
                                 launched=entry.get("launchedApps", []), workstation=False)
    return opened_apps.summary(settled) or "the run left no app it opened"


def admitted(expected, *, record=None, said=None):
    """Count the expected seconds of the hold this process took (slot) from now, as its work is admitted: the new
    expected release, or None when it moved none. Count from the end of coordinated acquisition and guard setup.
    Before coordinated admission, a release counted from taking the foreground passed while the run still waited
    behind another project's whole-host lane, leaving no time for a driver that stops at its lease's release
    (vocaro/queuekeeper#225, 2026-12-18). It never moves a release earlier, nor one of a lease this process did
    not take, such as the window an owner agreed on a workstation.
    The release is only an expectation, so a record that cannot be changed is said and the run goes on."""
    record = record or reservations.Record()
    said = said or (lambda text: print(text, file=sys.stderr, flush=True))
    owner = os.environ.get(reservations.OWNER)
    try:
        for attempt in range(ADMITTED_TRIES):
            entry = record.entry(reservations.FOREGROUND)
            if entry is None or not owner or entry.get("ownerChatID") != owner or not entry.get("activeRun") \
                    or entry.get("hostProcessIdentifier") != os.getpid():
                return None
            due = datetime.now(timezone.utc) + timedelta(seconds=expected)
            before = reservations.moment(entry.get("expectedReleaseBy"))
            if before is None or before >= due: return None
            try:
                record.update(reservations.FOREGROUND, owner=owner, revision=entry["revision"],
                              expectedReleaseBy=due.isoformat())
                return due.isoformat()
            except reservations.Stale:
                if attempt == ADMITTED_TRIES - 1: raise
    except (OSError, ValueError, reservations.Refused) as error:
        said(f"queuekeeper: the foreground's expected release stays as it was when the run took it: {error}")
    return None


def _claim(purpose, *, entry, record, owner, expected, deadline, acquire, admitted, eligible, ready):
    """Try the pair without holding the foreground while admission waits. If the record changes before
    reserve, give back the host capacity immediately. The attempt owns no screen-changing guards yet."""
    with contextlib.ExitStack() as attempt:
        try:
            if acquire is not None:
                if not acquire(attempt, max(0, deadline - time.monotonic()), eligible):
                    raise TimeoutError("heavy-work admission did not become available while waiting for the foreground")
                eligible()
                if found := ready(): raise refusal(found)
                eligible()
            release_by = (datetime.now(timezone.utc) + timedelta(seconds=expected)).isoformat()
            try:
                held = record.reserve(reservations.FOREGROUND, owner=owner, revision=(entry or {}).get("revision", 0),
                                      purpose=purpose, release_by=release_by,
                                      title=os.environ.get("QUEUEKEEPER_DISPATCHED_FROM"))
            except reservations.Stale:
                raise
            except reservations.Refused:
                if acquire is not None: eligible()
                raise
        except BaseException as error:
            # No command or guard has started. Release immediately even if the reservation record refused the claim.
            stopped = error if isinstance(error, processes.Interrupted) else processes.NotStarted(str(error))
            attempt.__exit__(type(stopped), stopped, stopped.__traceback__)
            if not isinstance(error, (resources.ForegroundDeferred, reservations.Stale)): raise
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{offload_host.mac_name()}'s foreground changed during coordinated admission")
            return None
        # The slot's guards and lease release run first, then the admission is returned.
        admitted.enter_context(attempt.pop_all())
        return held


@contextlib.contextmanager
def slot(purpose, *, timeout, expected=EXPECTED, record=None, poll=POLL, ready=None, said=None, again=None,
         acquire=None, **options):
    """Hold another Mac's foreground and, when acquire is supplied, coordinate the host admission."""
    admitted = contextlib.ExitStack()
    unstarted = processes.NotStarted("foreground acquisition or guard setup prevented the work from starting")
    outcome = (type(unstarted), unstarted, unstarted.__traceback__)
    try:
        with _slot(purpose, timeout=timeout, expected=expected, record=record, poll=poll, ready=ready, said=said,
                   again=again, acquire=acquire, admitted=admitted, **options) as owner:
            try:
                yield owner
                outcome = (None, None, None)
            except BaseException as error:
                outcome = (type(error), error, error.__traceback__)
                raise
    finally:
        # The foreground guards account for their own restoration. Host admission records the work's outcome,
        # including a failure before the guards let the work start.
        admitted.__exit__(*outcome)


@contextlib.contextmanager
def _slot(purpose, *, timeout, expected, record, poll, ready, said, again, acquire, admitted, **options):
    """Hold another Mac's mac-foreground for the run inside the block, without asking the owner.

    When acquire is supplied, it acquires the host slots in an attempt stack only while this request is eligible
    for the foreground. A changing reservation gives back a successful admission before the request tries again.

    It refuses on any other Mac, and, before taking anything, on another Mac that problems() finds not
    ready, which is a configuration problem for the owner. While another run holds the entry it waits,
    up to timeout seconds, then raises TimeoutError. A holder whose expected release falls after that deadline
    is judged at once: the wait says so, looks for GRACE seconds more in case it releases early, and then raises
    TimeoutError naming the release and again, the command to run after it (vocaro/queuekeeper#95). A new holder is
    judged anew. A stop raises processes.Interrupted before taking
    the foreground. An orphaned or uncertain entry needs attended recovery, except a case that a guard's own
    plugin lets the run recover itself, while it runs. Only after acquisition, each of GUARDS
    is entered for the run, with options, and left before the release.
    The entry records this process as its active run, so that the entry outlives a run that
    dies only as an orphan, and QUEUEKEEPER_DEVICE_OWNER names it for the block. The release records the
    block's outcome and whether the application in front before the run is in front after it. Before it releases
    the foreground, while the lease is still the run's, it quits the apps the run opened and reports those it leaves
    running (opened_apps.settle, vocaro/queuekeeper#104)."""
    record = record or reservations.Record()
    said = said or (lambda text: print(text, file=sys.stderr, flush=True))
    if not farm_mac(record):
        raise reservations.Refused("queuekeeper takes the foreground only on a Mac whose own settings say it takes "
                              "foreground work (`qk farm foreground NAME`); this Mac's needs a window the owner "
                              "agreed beforehand, which the session reserves as mac-foreground itself")
    found = (ready or problems)()
    if found: raise refusal(found)
    owner = f"queuekeeper {os.getpid()} on {offload_host.mac_name()}"
    if acquire is not None and resources.inherited():
        # This process cannot release the parent's heavy admission while waiting for a new screen.
        timeout = 0
    began = time.monotonic()
    deadline, announced = began + timeout, None
    # The wait's deadline as a time, to judge a holder's expected release by, and when the wait gives up on a holder
    # whose release falls after it: None while it waits for the deadline, as for a holder with no expected release.
    ends, judged, gives_up = datetime.now(timezone.utc) + timedelta(seconds=timeout), None, None
    again = again or "the same command"
    overrun_said = None

    def eligible():
        if processes.requested() is not None:
            raise processes.Interrupted(processes.requested(), "while waiting for the foreground and admission")
        snapshot = record.load()
        current = snapshot["devices"].get(reservations.FOREGROUND)
        line = reservations.waiting(snapshot, reservations.FOREGROUND)
        if (current is not None and reservations.condition(current) != "released"
                or not line or line[0]["owner"] != owner):
            raise resources.ForegroundDeferred("the foreground changed while waiting for admission")

    record.join(reservations.FOREGROUND, owner=owner, purpose=purpose)
    acquired = False
    try:
        while True:
            resources.leave_if_asked()
            entry = record.entry(reservations.FOREGROUND)
            if processes.requested() is not None:
                raise processes.Interrupted(processes.requested(), f"while waiting for {offload_host.mac_name()}'s foreground")
            state = reservations.condition(entry) if entry is not None else "released"
            if state == "released":
                line = reservations.waiting(record.load(), reservations.FOREGROUND)
                if not line or line[0]["owner"] != owner:
                    ahead = line[0]["owner"] if line else "unverified waiter"
                    lane_wait.waiting(lane_wait.FOREGROUND, f"next in line {ahead}")
                    if announced != ("queue", ahead):
                        said(f"queuekeeper: waiting for {offload_host.mac_name()}'s foreground, next in line {ahead}")
                        announced = ("queue", ahead)
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"{offload_host.mac_name()}'s foreground stayed claimed by {ahead} for {timeout:g}s")
                    time.sleep(poll)
                    continue
                entry = _claim(purpose, entry=entry, record=record, owner=owner, expected=expected, deadline=deadline,
                              acquire=acquire, admitted=admitted, eligible=eligible, ready=ready or problems)
                if entry is not None:
                    acquired = True
                    break
                continue
            # An uncertain entry whose run still runs is that run's to put right as it ends (the Apple plugin's VoiceOver
            # guard restores over its session's unverified restoration), and one being recovered is about to be free:
            # both are waited for like any holder.
            live = entry.get("activeRun") and entry.get("hostProcessStart") is not None \
                and reservations.runs(entry.get("hostProcessIdentifier"), entry.get("hostProcessStart"))
            if state in ("orphan", "uncertain") and not live and reservations.recovering(entry) is None:
                # A run whose work has stopped is recovered by the next one, which then takes the foreground.
                why = recover(entry, record=record, said=said)
                if why is None: continue
                current = record.entry(reservations.FOREGROUND) or entry
                command = offload_host.recover_command(reservations.FOREGROUND, current.get("revision"), "WHAT",
                                                       toolkit=TOOLKIT_ROOT)
                raise reservations.Refused(f"{offload_host.mac_name()}'s {reservations.FOREGROUND} is {state}, held by {entry.get('ownerChatID')} "
                                      f"for {entry.get('purpose')}, and is not recovered by itself: {why}. It needs "
                                      f"attended recovery first, on that Mac: `{command}`. To recover it remotely, run "
                                      "`qk devices recover --host HOST` on the calling Mac with the same recovery "
                                      "arguments and the holding Mac's SSH name")
            holder, due = entry.get("ownerChatID"), entry.get("expectedReleaseBy")
            lane_wait.waiting(lane_wait.FOREGROUND, f"held by {holder} for {entry.get('purpose')}, expected release {due}")
            now = time.monotonic()
            if (holder, due) != judged:
                # Judged against each holder, and again when its expected release moves.
                gives_up = min(now + GRACE, deadline) if lane_wait.after_deadline(due, ends) is not None else None
                judged = (holder, due)
            late_by = overrun(due)
            if late_by is not None and overrun_said != judged:
                said(f"queuekeeper: {holder} has held {offload_host.mac_name()}'s foreground {duration(late_by)} past its "
                     f"expected release, {due}; it may take longer")
                overrun_said = judged
            if judged != announced:
                after = (f", after this wait's deadline, {ends.isoformat()}: looking again for {gives_up - now:.0f}s in case "
                         f"it releases early, then ending with nothing run; run `{again}` after {due}"
                         if gives_up is not None else "")
                said(f"queuekeeper: waiting for {offload_host.mac_name()}'s foreground, held by {holder} for {entry.get('purpose')}, "
                     f"expected release {due}{after}")
                announced = judged
            late = (f"; its expected release, {due}, falls after this wait's deadline, {ends.isoformat()}. Run `{again}` "
                    f"after {due}" if gives_up is not None else "")
            if now >= deadline:
                raise TimeoutError(f"{offload_host.mac_name()}'s foreground stayed held by {holder} for {timeout:g}s{late}")
            if gives_up is not None and now >= gives_up:
                raise TimeoutError(f"{offload_host.mac_name()}'s foreground stayed held by {holder} for {now - began:.0f}s{late}")
            time.sleep(poll)
    finally:
        if not acquired: record.leave(reservations.FOREGROUND, owner=owner)
    entry = record.update(reservations.FOREGROUND, owner=owner, revision=entry["revision"], activeRun=True,
                          hostProcessIdentifier=os.getpid())
    held_from = time.monotonic()
    identity = reservations.identity(entry)
    before = front()
    opened, own = opened_apps.read(), opened_apps.checkout()
    if opened is not None:
        # For a recovery of the run, should its process die before its release quits the apps it opened (recover).
        entry = record.update(reservations.FOREGROUND, owner=owner, revision=entry["revision"],
                              runApps={"before": opened, "checkout": own})
    said(f"queuekeeper: holding {offload_host.mac_name()}'s foreground as {owner} for {purpose}; {before or 'no application'} is in front")
    previous = os.environ.get(reservations.OWNER)
    os.environ[reservations.OWNER] = owner
    outcome = "ended by an exception"
    uncertain = False
    try:
        with contextlib.ExitStack() as guards:
            for guard in GUARDS: guards.enter_context(guard(owner, record=record, said=said, **options))
            yield owner
        outcome = "the run's work ended"
    except BaseException as error:
        # A guard's failure whose original state it verified afterwards leaves the lease to release.
        uncertain = getattr(error, "restored", True) is False
        raise
    finally:
        if previous is None: os.environ.pop(reservations.OWNER, None)
        else: os.environ[reservations.OWNER] = previous
        current = record.entry(reservations.FOREGROUND)
        same_lease = current is not None and current.get("ownerChatID") == owner \
            and reservations.identity(current) == identity
        # Only while the lease is the run's: an app that opened after another run took the foreground is that run's.
        launched = (current or {}).get("launchedApps", [])
        try:
            # Any Mac but the second is the owner's workstation, where only the apps the run is shown to own are its.
            settled = opened_apps.settle(opened, own, said=said, launched=launched,
                                         workstation=not farm_mac(record)) \
                if same_lease and reservations.condition(current) != "released" else None
        except Exception as error:  # a release goes ahead however the apps' look went
            said(f"queuekeeper: could not quit the apps the run opened: {error}")
            settled = {"quit": [], "left": [f"the running apps could not be settled: {error}"]}
        apps = opened_apps.summary(settled) or \
            (f"apps the run opened: none of {', '.join(launched)} ran at the release" if launched else None)
        after = front()
        # Apps readable at both ends, none new and none launched by the session: the screen sat unused.
        idle = unused(time.monotonic() - held_from) if same_lease and opened is not None and settled is None \
            and not launched and not uncertain else None
        if idle: said(idle)
        if uncertain or not same_lease or reservations.condition(current) in ("orphan", "uncertain", "released"):
            said("queuekeeper: foreground retained: a guard's restoration or owned-process state is unverified")
        else:
            entry = record.update(reservations.FOREGROUND, owner=owner, revision=current["revision"], activeRun=False)
            restored = before is not None and before == after
            record.release(reservations.FOREGROUND, owner=owner, revision=entry["revision"], outcome=outcome,
                           restoration=f"in front before the run: {before or 'unread'}; after it: {after or 'unread'}; "
                                       "the lease's guards put back what they changed, or changed nothing"
                                       + (f"; {apps}" if apps else "")
                                       + ("; it opened no app although it held the foreground over "
                                          f"{duration(MAX_HOLD)}" if idle else ""),
                           frontmost="restored" if restored else "not-ours", apps_quit=apps)
            said(f"queuekeeper: released {offload_host.mac_name()}'s foreground; {after or 'no application'} is in front")


def main(argv=None):
    """`python3 -m queuekeeper_mac_desktop.foreground check`: what this Mac lacks for foreground work started over
    SSH, each with the owner's fix; exit 0 when nothing."""
    argv = sys.argv[1:] if argv is None else argv
    if argv != ["check"]:
        print("usage: python3 -m queuekeeper_mac_desktop.foreground check", file=sys.stderr)
        return 2
    found = problems()
    for problem, fix in found: print(f"{problem}: {fix}")
    if not found: print("ready for foreground work started over SSH")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
