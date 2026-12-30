"""The runner's interface (API_VERSION 1), over Queuekeeper's own mute helpers and the tests' stand-in simulators.

capture runs the probe's command on the booted member as AXVerify's does: sound cues off and the mute held before
it (the same readings, HOLD_PAUSE apart and not a second), the volume read each second while it runs, a stop at the deadline or on `cancel`, VoiceOver switched off after.
It judges the run by the command's exit status instead of reading a test's end from its log, and it writes the
same two files, KIND.log and KIND.transcript.txt. capture_tests does the same for several selections and gives each
the run's outcome, except that a clean run leaves each test FAKE_RUNNER_WAITS names, {test: skip reason}, unmeasured by
a host wait and the others passed, as AXVerify's does. FAKE_RUNNER_API gives another API_VERSION, and FAKE_RUNNER_ONE_TEST a runner without capture_tests."""
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time
from types import SimpleNamespace

from queuekeeper_apple.simulators import speech

API_VERSION = int(os.environ.get("FAKE_RUNNER_API", "1"))
USES = ("queuekeeper_apple",)
OUTCOMES = ("captured", "failed", "unmeasured", "canceled")
# Between the mute hold's readings, in place of hold_mute's second: a stand-in's volume settles at once, so the
# pause shows nothing, and test_speech checks hold_mute's own pacing against a clock of its own (vocaro/queuekeeper#639).
HOLD_PAUSE = 0.01


@dataclass(frozen=True)
class Probe:
    test: str
    host_timeouts: tuple = ()


@dataclass
class Capture:
    outcome: str
    status: int
    reasons: list
    lines: list
    transcript: Path
    log: Path
    bundle: Path
    phrases: list
    source: str
    unmuted: list
    unread: list
    started: bool
    seconds: float


@dataclass(frozen=True)
class Selection:
    test: str
    host_timeouts: tuple = ()


@dataclass
class TestsCapture(Capture):
    tests: list = field(default_factory=list)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def keep_muted(session):
    """Mute the member again when its volume came back, and note it."""
    try:
        volume = speech.state(session.udid, "audio", timeout=5)["volume"]
        if volume != 0:
            speech.state(session.udid, "audio", "--volume", "0")
            session.unmuted.append(f"{now()} UNMUTED the volume was {volume}; muted again")
    except (RuntimeError, ValueError, KeyError):
        session.unread.append(f"{now()} VOLUME gave no reading for this check")


def stop(process):
    """Interrupt the command's process group, then terminate and kill it if it stays."""
    for number, wait in ((signal.SIGINT, 10), (signal.SIGTERM, 5), (signal.SIGKILL, 5)):
        if process.poll() is not None: return
        os.killpg(process.pid, number)
        try: return process.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            if number == signal.SIGKILL: raise


def finish(outcome, status, reasons, **kept):
    return Capture(outcome, status, reasons, [], kept["transcript"], kept["log"], kept.get("bundle"), kept.get("phrases", []),
                   "xcodebuild's output", kept.get("unmuted", []), kept.get("unread", []), kept["started"], kept.get("seconds", 0.0))


def command_selections(command, host_timeouts=None):
    return [Selection(word.split(":", 1)[1], tuple(host_timeouts or ())) for word in command
            if word.startswith("-only-testing:")]


def capture_tests(udid, command, output, *, deadline, selections=None, header=(), **options):
    chosen = command_selections(command) if selections is None else selections
    if not chosen or any(selection.test.count("/") not in (1, 2) for selection in chosen):
        raise ValueError("a selection names TARGET/CLASS or TARGET/CLASS/METHOD")
    names = [selection.test for selection in chosen]
    run = capture(udid, command, output, deadline=deadline, probe=Probe(" ".join(names)),
                  header=(*(f"SELECTED {name}" for name in names), *header), **options)
    outcome = {"captured": "passed"}.get(run.outcome, run.outcome)
    tests = [SimpleNamespace(test=name, outcome=outcome, reasons=tuple(run.reasons)) for name in names]
    run.reasons = [f"{name}: {reason}" if run.status == 3 else reason for name in names[:1] for reason in run.reasons]
    waits = json.loads(os.environ.get("FAKE_RUNNER_WAITS", "{}"))
    if waits and run.outcome == "captured":
        for each in tests:
            if each.test in waits: each.outcome, each.reasons = "unmeasured", (f"host-imposed wait: {waits[each.test]}",)
        run.outcome, run.status = "unmeasured", 3
        run.reasons = [f"{each.test}: {reason}" for each in tests for reason in each.reasons]
    return TestsCapture(**vars(run), tests=tests)


if os.environ.get("FAKE_RUNNER_ONE_TEST"): del capture_tests


def capture(udid, command, output, *, deadline, probe, kind=None, bundle=None, grace=120, cancel=None, environment=None,
            header=(), silence=True, **_):
    output = Path(output)
    kind = kind or udid
    log, transcript = output / f"{kind}.log", output / f"{kind}.transcript.txt"
    log.unlink(missing_ok=True)
    cancel = cancel or threading.Event()
    kept = dict(log=log, transcript=transcript, bundle=bundle)
    notes = [f"{now()} PROBE {probe.test}", *(f"{now()} {line}" for line in header)]
    def written(result, *lines):
        transcript.write_text("\n".join([*notes, *lines]) + "\n")
        return result
    if silence:
        try: off, why = speech.silence_cues(udid), "it did not read back off"
        except (RuntimeError, OSError, subprocess.SubprocessError) as error: off, why = False, str(error).strip()
        if not off:
            reason = f"VoiceOver's sound cues could not be switched off ({why}), so the probe did not start"
            return written(finish("unmeasured", 125, [reason], started=False, **kept), reason)
        try: speech.hold_mute(udid, sleep=lambda _: time.sleep(HOLD_PAUSE))
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
            reason = f"the simulator could not be muted ({error}), so the probe did not start"
            return written(finish("unmeasured", 125, [reason], started=False, **kept), reason)
    if cancel.is_set():
        return written(finish("canceled", 130, ["the run was canceled before the probe started"], started=False, **kept))
    session = SimpleNamespace(udid=udid, unmuted=[], unread=[])
    with log.open("wb") as written_log:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=written_log, stderr=subprocess.STDOUT,
                                   start_new_session=True, env={**os.environ, **(environment or {})})
    began, ended = time.monotonic(), None
    while process.poll() is None:
        if cancel.is_set(): ended = "canceled"
        elif time.monotonic() - began >= deadline: ended = "deadline"
        if ended:
            stop(process)
            break
        keep_muted(session)
        # A second to the next reading, cut short by a cancel or by the command's end.
        due = time.monotonic() + 1  # wall-clock: the pace of the readings, no limit on the wait
        while process.poll() is None and time.monotonic() < due and not cancel.wait(0.02): pass
    keep_muted(session)
    problems = []
    try:
        if speech.state(udid, "voiceover")["enabled"]:
            still = speech.state(udid, "voiceover", "--disable")["enabled"]
            problems.append("VoiceOver was not off after the run")
            if still: problems.append("VoiceOver could not be switched off")
        if speech.state(udid, "audio")["volume"] != 0 or session.unmuted:
            problems.append("the mute was not held")
    except (RuntimeError, ValueError, KeyError) as error:
        problems.append(f"VoiceOver's state is unknown: {error}")
    text = log.read_text(errors="replace") if log.exists() else ""
    phrases = [line.removeprefix("VOICEOVER_EVENT ") for line in text.splitlines() if line.startswith("VOICEOVER_EVENT ")]
    kept.update(started=True, phrases=phrases, unmuted=session.unmuted, unread=session.unread, seconds=time.monotonic() - began)
    if ended == "canceled": result = finish("canceled", 130, ["the run was canceled", *problems], **kept)
    elif ended == "deadline" and not problems: result = finish("unmeasured", 124, [f"the run reached its deadline of {deadline:g} s"], **kept)
    elif process.returncode == 0 and not problems and "Test skipped - Unmeasured:" in text:
        reasons = [f"host-imposed wait: {line.split('Unmeasured: ', 1)[1]}" for line in text.splitlines()
                   if "Test skipped - Unmeasured: " in line]
        result = finish("unmeasured", 3, reasons, **kept)
    elif process.returncode == 0 and not problems: result = finish("captured", 0, [], **kept)
    else: result = finish("failed", 1, ["the probe's test failed", *problems], **kept)
    return written(result, *(f"{now()} {line}" for line in phrases + session.unmuted))
