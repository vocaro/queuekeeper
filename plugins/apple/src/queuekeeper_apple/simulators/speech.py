"""The mute and sound-cue helpers that keep a simulator's VoiceOver unheard.

The pool and its template warm-up use them. AXVerify's simulator runner captures and judges a `--voiceover` run
(voiceover_capture.py); nothing here does."""
import json
import os
from pathlib import Path
import plistlib
import subprocess
import time
from typing import NamedTuple
from xml.parsers.expat import ExpatError
from . import __name__ as _package_name

# VoiceOver's Sounds switch (Settings > Accessibility > VoiceOver > Audio > Sounds & Haptics), which
# its process reads at start from its own preferences domain. Its sound cues play through the
# simulator's system-sound server, which ignores the volume the mute sets, so a muted simulator still
# plays them through the Mac.
CUE_DOMAIN, CUE_KEY = "com.apple.VoiceOverTouch", "VoiceOverUseSoundEffects"
# Where a simulator keeps that domain, under its data folder.
CUE_PREFERENCES = Path("Library/Preferences") / f"{CUE_DOMAIN}.plist"
# Tries of each spawned command in silence_cues, 30 s each: a host that gave no answer in 30 s on one take
# answered in 4 to 5 s on another at a higher load, so a limit taken from the load
# would not help. How often a second try answers is unmeasured.
CUE_ATTEMPTS = 3


class NoAnswer(RuntimeError):
    """A command reached its limit, which says nothing of what it would have answered."""

def run(*command, timeout=60):
    """One bounded command: its output, or a RuntimeError that names it."""
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise NoAnswer(f"No answer in {timeout} s: {' '.join(command)}") from None
    if result.returncode:
        raise RuntimeError(f"{' '.join(command)}: {(result.stderr or result.stdout).strip()}")
    return result.stdout


def state(udid, kind, *change, timeout=20, run_command=None):
    """devicectl's reading of a simulator's `audio` or `voiceover` state, after an optional change."""
    run = run_command or globals()["run"]
    if change:
        run("xcrun", "devicectl", "device", "settings", kind, "--device", udid, *change, timeout=timeout)
    answer = run("xcrun", "devicectl", "device", "info", kind, "--device", udid, "--quiet", "--json-output", "-", timeout=timeout)
    return json.loads(answer)["result"]


def silence_cues(udid, run_command=None):
    """Switch VoiceOver's sound cues off on the booted simulator udid; whether they then read off.

    VoiceOver reads the switch when it starts, so call this before VoiceOver is switched on. The
    setting is in the simulator's data container: a member cloned from a template that has it keeps
    it. A command that gives no answer is tried again, up to CUE_ATTEMPTS times; one that fails, or never
    answers, raises RuntimeError, as run does. A member the pool boots has the setting before its boot
    (silence_cues_at_rest), which needs no answer from the simulator."""
    run = run_command or globals()["run"]
    def answered(*arguments):
        for attempt in range(1, CUE_ATTEMPTS + 1):
            try:
                return run("xcrun", "simctl", "spawn", udid, "defaults", *arguments, timeout=30)
            except NoAnswer:
                if attempt == CUE_ATTEMPTS: raise
    answered("write", CUE_DOMAIN, CUE_KEY, "-bool", "false")
    return answered("read", CUE_DOMAIN, CUE_KEY).strip() == "0"


def silence_cues_at_rest(data):
    """Switch VoiceOver's sound cues off in the data folder of a shut-down simulator, for it to read when it
    boots. Unlike silence_cues it waits on no simulator, so a loaded host cannot time it out
    (historical issue 310). The domain's other settings stay, and a file that already holds it off is not
    touched: a reset or a clone shares its blocks with its template. OSError or ValueError when it cannot
    be written or the file is not a dictionary property list."""
    path = Path(data) / CUE_PREFERENCES
    try:
        settings = plistlib.loads(path.read_bytes())
    except FileNotFoundError:
        settings = {}
    except ExpatError as error:
        raise ValueError(f"{path} is not a valid property list: {error}") from error
    if not isinstance(settings, dict):
        raise ValueError(f"{path} is not a dictionary")
    if settings.get(CUE_KEY) is False:
        return
    settings[CUE_KEY] = False
    path.parent.mkdir(parents=True, exist_ok=True)
    written = path.with_name(f"{path.name}.{os.getpid()}")
    written.write_bytes(plistlib.dumps(settings, fmt=plistlib.FMT_BINARY))
    os.replace(written, path)


# Readings of volume 0 in a row, one a second, before VoiceOver may speak on a member: 20 of 24 kept or
# cloned members put their volume back to 60 3 to 17 s after the mute, so the
# mute is held as the pool's template warm-up holds it (template.MUTE_HELD and MUTE_LIMIT).
MUTE_HELD = 20
MUTE_LIMIT = 90
# The volume devicectl reads and sets is the state SpringBoard publishes, as com.apple.springboard.volumestate.
# Each SpringBoard publishes its own volume when it starts, 60 on a member reset from its template: after a boot,
# when it may start well after `bootstatus -b`, and again after it restarts. Until then the state reads 0 and a
# mute changes nothing that lasts. A reset iPhone 17 Pro on iOS 27.0 (24A434), bootstatus done, read 0 for 20 to
# 31 s before SpringBoard put 60, and its SpringBoard crashed at startup in one of three runs and put 60 again 6 s
# later (vocaro/queuekeeper#54). So the readings of 0 count only once SpringBoard has published: its ringer state,
# 0 before then, reads 1 for a ringer that is on, as a member's is, and a reading other than 0 is SpringBoard's own.
RINGER_STATE = "com.apple.springboard.ringerstate"
# Seconds to wait for SpringBoard to publish, from the first mute; MUTE_LIMIT then runs from when it has.
PUBLISH_LIMIT = 300


def published(udid, run_command=None):
    """Whether SpringBoard has published its audio state on the booted simulator udid, by its ringer state: True
    once it reads other than 0, False while it reads 0, None with no answer in 5 s."""
    run = run_command or globals()["run"]
    try:
        answer = run("xcrun", "simctl", "spawn", udid, "notifyutil", "-g", RINGER_STATE, timeout=5)
        return int(answer.split()[-1]) != 0
    except (RuntimeError, IndexError, ValueError):
        return None


class MuteHold(NamedTuple):
    """What hold_mute returns. A field added later goes at the end and breaks a caller that unpacks every
    field, so read them by name."""
    seconds: float      # how long the hold took
    unmuted: list       # the other volumes read, each muted again
    published: float    # seconds until SpringBoard was seen to have published its audio state


def hold_mute(udid, *, state_reader=None, publisher=None, readings=MUTE_HELD, limit=MUTE_LIMIT,
              publish_limit=PUBLISH_LIMIT, sleep=time.sleep, clock=time.monotonic):
    """Mute the booted simulator udid and read its volume each second until it has read 0 `readings` times
    in a row after SpringBoard published its audio state (publisher, by default published), muting it again on
    any other reading; a reading with no answer neither counts nor breaks the run. Returns a MuteHold (seconds it
    took, the other volumes read, seconds until SpringBoard was seen to have published); RuntimeError when SpringBoard did
    not publish within publish_limit seconds, the volume did not hold within limit seconds of that, or the first
    mute failed."""
    state = state_reader or globals()["state"]
    publisher = publisher or published
    unmuted, held, began, ready = [], 0, clock(), None
    state(udid, "audio", "--volume", "0")
    while held < readings:
        if ready is None and clock() - began > publish_limit:
            raise RuntimeError(f"SpringBoard did not publish the volume in {publish_limit:g} s, so a mute would not last")
        if ready is not None and clock() - ready > limit:
            raise RuntimeError(f"the volume did not hold at 0 for {readings} readings in {limit:g} s"
                               + (f" (it read {', '.join(map(str, unmuted))})" if unmuted else ""))
        if ready is None and publisher(udid): ready = clock()
        try:
            volume = state(udid, "audio", timeout=5)["volume"]
        except (RuntimeError, ValueError, KeyError):
            volume = None
        if volume == 0:
            if ready is not None: held += 1
        elif volume is not None:
            if ready is None: ready = clock()
            held = 0
            unmuted.append(volume)
            state(udid, "audio", "--volume", "0")
        if held < readings: sleep(1)
    return MuteHold(clock() - began, unmuted, ready - began)


# Nothing here reads this. AXVerify's and vocaro-engineering's plugins still assign it, and a vocaro-engineering test
# reads it when none has; it goes once they stop (vocaro/queuekeeper#526).
ACTIVATION = None
