"""`qk simulator-tests --voiceover`'s live capture, delegated to AXVerify's simulator runner.

The runner, `axverify.voiceover.simulator_runner`, takes a booted member this run holds and its probe's
`xcodebuild test-without-building` command; it switches VoiceOver's sound cues off, holds the volume at 0,
watches it while the probe runs, stops the probe at its deadline or on a cancel, switches off a VoiceOver the
probe left on, writes KIND.log and KIND.transcript.txt, and classifies the run. Admission, leases, boot, the
result bundle's reading and the lane's records stay in matrix.py. The runner is AXVerify's, so it is imported
here, and only for a run that asks for --voiceover: an ordinary run never imports it (doc/user_guide.md,
"VoiceOver").
"""
import importlib
import threading
from typing import NamedTuple

from queuekeeper import processes

MODULE = "axverify.voiceover.simulator_runner"
# The runner's API_VERSION this adapter was written for. A runner with another one changed a name, an argument
# or an outcome in a way that breaks this module.
API_VERSION = 1
# The plugin entry that makes AXVerify importable: it puts AXVerify's `src/python` on the import path, on this
# Mac and on a farm Mac alike (each Mac links its own checkout beside the project).
PLUGIN = '{"module": "axverify.queuekeeper_extension", "path": "../AXVerify/src/python"}'
# A skip reason this adapter treats as a wait the host imposed: any `Unmeasured:` skip, as the matrix reports one.
HOST_TIMEOUTS = (r"^Unmeasured:",)
# How often the stop signals Queuekeeper carries out (processes.requested) are looked for while a probe runs.
STOP_POLL = 0.2
# The exit status of the runner's result for a probe stopped at its deadline with nothing else wrong.
STATUS_DEADLINE = 124


class Unavailable(RuntimeError):
    """The AXVerify runner a --voiceover run needs cannot be used; the message says what to do."""


def runner():
    """The runner module, imported now; Unavailable, naming the fix, when AXVerify is missing or its runner's
    API_VERSION is not API_VERSION."""
    try:
        module = importlib.import_module(MODULE)
    except ModuleNotFoundError as error:
        if error.name is not None and MODULE.startswith(error.name):
            raise Unavailable(
                f"--voiceover needs AXVerify's {MODULE} (API_VERSION {API_VERSION}), and AXVerify is not "
                f"installed here. Check out https://github.com/vocaro/AXVerify beside the project and list "
                f"{PLUGIN} in queuekeeper.json's plugins, or put its src/python on PYTHONPATH") from None
        raise Unavailable(f"--voiceover could not load AXVerify's {MODULE}: {error}") from error
    except ImportError as error:
        raise Unavailable(f"--voiceover could not load AXVerify's {MODULE}: {error}") from error
    found = getattr(module, "API_VERSION", None)
    if found != API_VERSION:
        try: package = f" (axverify {importlib.import_module('axverify').__version__})"
        except (ImportError, AttributeError): package = ""
        raise Unavailable(
            f"--voiceover needs AXVerify's {MODULE} with API_VERSION {API_VERSION}, and the AXVerify here has "
            f"{found!r}{package}. Update the AXVerify checkout, or Queuekeeper, so that they agree")
    return module


def probe_test(passed):
    """The one test `-only-testing:` names among the test arguments, or None when they name none or several: the
    runner confirms that exactly one test ran."""
    named = [word.split(":", 1)[1] for word in passed if word.startswith("-only-testing:")]
    return named[0] if len(named) == 1 else None


class Result(NamedTuple):
    """What watched returns: the runner's Capture, and the signal that stopped the run, or None."""
    capture: object
    stopped: int | None


def watched(module, udid, command, output, *, deadline, kind, test, environment, header, bundle):
    """Run the probe under the runner, which holds the cues and the mute, and return a Result. A stop signal
    Queuekeeper's run received (processes.requested) sets the runner's cancel event, which stops the probe and
    cleans up the member, so that the signal ends the run after it returns; the runner never releases the
    member."""
    cancel, finished = threading.Event(), threading.Event()
    def watch():
        while not finished.wait(STOP_POLL):
            if processes.requested() is not None:
                cancel.set()
                return
    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        capture = module.capture(udid, command, output, deadline=deadline, kind=kind, bundle=bundle, cancel=cancel,
                                 environment=environment, header=header,
                                 probe=module.Probe(test, HOST_TIMEOUTS), say=lambda *_: None)
    finally:
        finished.set()
        watcher.join(timeout=5)
    return Result(capture, processes.requested() if capture.outcome == "canceled" else None)


def heard(capture):
    """The reasons a run leaves its simulator heard or speaking, which no test result excuses: its volume came back
    or did not read 0, or VoiceOver stayed on or could not be read."""
    hold = ("the mute was not held", "VoiceOver could not be switched off", "VoiceOver's state is unknown",
            "the volume came back")
    return list(capture.unmuted) + [reason for reason in capture.reasons if reason.startswith(hold)]


def host_wait(reasons):
    """The skip reasons of an unmeasured run that waited for the host, as the runner words them."""
    return [reason.removeprefix("host-imposed wait: ") for reason in reasons]


def phrases(text):
    """The lines of a probe's log that carry what VoiceOver said or showed."""
    return [line for line in text.splitlines() if line.startswith(("VOICEOVER_EVENT ", "VOICEOVER_TREE "))]


def summary(capture):
    """One line for what the run left behind, as the matrix says it after each member's tests."""
    problems = heard(capture)
    if capture.outcome == "captured" and not problems:
        text = "VoiceOver off and the volume 0 after the tests"
    else:
        text = "; ".join(problems or capture.reasons) or capture.outcome
    unread = f"; {len(capture.unread)} volume checks got no reading" if capture.unread else ""
    return text + unread
