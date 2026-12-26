"""A pool's warmed template: one simulator per kind (device type and runtime) that has booted once, heard
VoiceOver speak and used the system's voices twice with a reboot between, from which the pool clones new
members and resets taken ones.

A new simulator's first boot migrates its data, and VoiceOver's first start on it waits for its voice
database, which took 40 to 60 s on a quiet Mac and minutes on a loaded one. The first request for the
system's voices (`AVSpeechSynthesisVoice.speechVoices()`) on a freshly erased simulator makes its
accessibility assets daemon build its voice database in memory, an idle wait of 285 to 344 s in each of
a member's xcodebuild clones with another Mac to itself and past 1,900 s beside another gate, while
clones of a member that had used its voices twice, with a reboot between, answered in 11 to 13 s
(historical issue 946, historical issue 172). `simctl clone` copies a shut-down device's data, and so
does the pool's reset, so a member cloned from or reset to a settled template boots past all of it.
warm() does the warming on a template the pool holds and has created: boot to `bootstatus -b`, read
the guest's runtime build, switch VoiceOver's sound cues off, mute it, switch VoiceOver on until it
speaks and off again, then use the voices, by a program `simctl spawn` runs in the simulator as a test
process would (voices_tool), reboot and use them again; a template whose second use answered is
settled. The pool shuts it down, records what warm() returns in the template's device-record entry
and releases it. Nothing here reserves, creates, clones or deletes a device.
"""
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import tempfile
import time

from queuekeeper import waiting
from ..sources import BUILD_ROOT, ROOT, source_path
from . import lifecycle, runtime_identity, speech
from .speech import CUE_DOMAIN, CUE_KEY

# What the speech extension logs for each phrase VoiceOver speaks, in VoiceOver's vot log; the first one says VoiceOver has its voice.
SPEECH = "Processing markup for voice locale"
PREDICATE = 'process == "vot" OR process == "MauiAUSP"'
# Seconds VoiceOver may stay silent after it is switched on; under saturation it took up to 292 s.
VOICEOVER_LIMIT = 600
# Seconds one use of the system's voices may take. A member's own first use took 53 to 173 s with another
# Mac to itself and 24 s after a reboot; beside another gate a clone's first use passed 1,900 s.
VOICES_LIMIT = 900
# Inside a take, a kind's first creation or reset warms its template before the lane's own work begins,
# so the boot, VoiceOver and each use of the voices get shorter limits there: VoiceOver the probe's
# default start limit. A template VoiceOver left cold, or whose voices did not settle, is out of use:
# never cloned or copied into a member, and remade by the next take, a bounded number of times
# (pool.REMAKE_LIMIT, vocaro/queuekeeper#203); `qk apple simulator-pool template` remakes it with the full limits.
TAKE_BOOT = 300
TAKE_VOICEOVER_LIMIT = 180
# VoiceOver's wait stretches by the host's load per core, as other waits on a loaded Mac do (queuekeeper.waiting),
# but never past VOICEOVER_LIMIT: a take does not wait longer than the full warm-up would (vocaro/queuekeeper#550).
# A template whose VoiceOver stayed silent keeps its `vot` log here, named for its udid.
SILENT_LOGS = BUILD_ROOT / "simulator-template-logs"
TAKE_VOICES_LIMIT = 300
# VoiceOver starts only once speech.hold_mute has held the mute, as before a --voiceover run's tests:
# MUTE_HELD readings of 0 in a row, one a second, within MUTE_LIMIT seconds of SpringBoard publishing the volume.
MUTE_HELD, MUTE_LIMIT = speech.MUTE_HELD, speech.MUTE_LIMIT
# The program that makes the voices' first use as a test process does: the voices' list, then each
# language's own voice (plugins/apple/src/queuekeeper_apple/_native/simulator-voices.swift). It is built once per source, SDK
# and target beside the toolkit, as duo_pose builds its helper, and signed ad hoc so that it runs.
VOICES_SOURCE = "simulator-voices.swift"
VOICES_BUILD = BUILD_ROOT / "simulator-voices"
VOICES_TARGET = f"{platform.machine()}-apple-ios17.0-simulator"
BUILD_TIMEOUT, QUERY_TIMEOUT = 300, 60
# Its lines: the seconds since it started, then what it did.
SPEECH_VOICES = re.compile(r"^(?P<seconds>\d+\.\d+) speechVoices (?P<count>\d+)$", re.M)
LANGUAGES = re.compile(r"^(?P<seconds>\d+\.\d+) languages (?P<own>\d+) of (?P<count>\d+) have their own voice$", re.M)


class WarmFailed(RuntimeError):
    """The template did not boot, or its runtime build could not be read, so it is not a template."""


class ToolUnbuilt(RuntimeError):
    """The voices program could not be built, so no template settles its voices until it can."""


def devicectl(*arguments, timeout=30):
    """xcrun devicectl device's result, never raising for its status. A command past its limit reads 124."""
    try:
        return subprocess.run(["xcrun", "devicectl", "device", *arguments], capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(arguments, 124, "", f"timed out after {timeout} s")


def log_stream(udid, path):
    """VoiceOver's and the speech extension's log on this simulator, written to path until stopped."""
    with open(path, "w") as output:
        return subprocess.Popen(["xcrun", "simctl", "spawn", udid, "log", "stream", "--level", "debug", "--style",
                                 "compact", "--predicate", PREDICATE], stdout=output, stderr=subprocess.STDOUT,
                                start_new_session=True)


def reading(devicectl, udid, kind):
    """devicectl's reading of the simulator's `audio` or `voiceover` state, or None without an answer."""
    answer = devicectl("info", kind, "--device", udid, "--quiet", "--json-output", "-", timeout=10)
    try:
        return json.loads(answer.stdout)["result"] if answer.returncode == 0 else None
    except (ValueError, KeyError, TypeError):
        return None


def devicectl_state(devicectl):
    """speech.state through this module's devicectl, for speech.hold_mute: after a change nothing, else the
    reading; RuntimeError for a change that did not succeed or a reading that could not be read."""
    def state(udid, kind, *change, timeout=20):
        if change:
            done = devicectl("settings", kind, "--device", udid, *change, timeout=timeout)
            if done.returncode:
                raise RuntimeError(f"devicectl settings {kind} {' '.join(change)} exited {done.returncode}: "
                                   f"{(done.stderr or done.stdout).strip()}")
            return {}
        answer = devicectl("info", kind, "--device", udid, "--quiet", "--json-output", "-", timeout=timeout)
        try:
            if answer.returncode == 0: return json.loads(answer.stdout)["result"]
        except (ValueError, KeyError, TypeError):
            pass
        raise RuntimeError(f"devicectl info {kind} gave no reading")
    return state


def simctl_run(simctl):
    """speech.run through the warm-up's simctl, for speech.published: an `xcrun simctl` command's output, or
    RuntimeError when it exits other than 0 or reaches its limit."""
    def run(*command, timeout=60):
        if command[:2] != ("xcrun", "simctl"):
            raise ValueError(f"not a simctl command: {' '.join(command)}")
        done = simctl(*command[2:], timeout=timeout)
        if done.returncode:
            raise RuntimeError(f"{' '.join(command)} exited {done.returncode}: {(done.stderr or '').strip()}")
        return done.stdout
    return run


def confirmed_off(devicectl, udid):
    """Whether devicectl reads VoiceOver off, switching it off once more when it does not."""
    if (reading(devicectl, udid, "voiceover") or {}).get("enabled") is False:
        return True
    devicectl("settings", "voiceover", "--device", udid, "--disable")
    return (reading(devicectl, udid, "voiceover") or {}).get("enabled") is False


def run(*command, timeout):
    """One bounded command's result, never raising for its status; 124 past its limit."""
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(command, 124, "", f"timed out after {timeout} s")


def voices_tool(build=VOICES_BUILD, source=None, run=run):
    """The signed voices program for the current source, target and iOS Simulator SDK, built first when
    there is none; ToolUnbuilt when it cannot be built."""
    source = Path(source or source_path(VOICES_SOURCE))
    identity = []
    for query in ("--show-sdk-path", "--show-sdk-build-version"):
        answer = run("xcrun", "--sdk", "iphonesimulator", query, timeout=QUERY_TIMEOUT)
        if answer.returncode != 0 or not answer.stdout.strip():
            raise ToolUnbuilt(f"no iOS Simulator SDK: xcrun {query} failed: {answer.stderr.strip() or 'no output'}")
        identity.append(answer.stdout.strip())
    digest = hashlib.sha256(source.read_bytes())
    for part in (VOICES_TARGET, *identity):
        digest.update(b"\0" + part.encode())
    binary = Path(build) / f"simulator-voices-{digest.hexdigest()[:16]}"
    if binary.is_file() and os.access(binary, os.X_OK):
        return binary
    binary.parent.mkdir(parents=True, exist_ok=True)
    # Built and signed under a name of its own, so a concurrent warm-up never sees it half made.
    handle, scratch = tempfile.mkstemp(prefix=binary.name + ".", suffix=".tmp", dir=binary.parent)
    os.close(handle)
    try:
        built = run("xcrun", "--sdk", "iphonesimulator", "swiftc", "-O", "-target", VOICES_TARGET, str(source), "-o",
                    scratch, timeout=BUILD_TIMEOUT)
        if built.returncode != 0:
            raise ToolUnbuilt(f"the voices program did not build: {(built.stderr or built.stdout).strip()[-500:]}")
        signed = run("codesign", "--force", "--sign", "-", "--identifier", "simulator-voices", scratch,
                     timeout=QUERY_TIMEOUT)
        if signed.returncode != 0:
            raise ToolUnbuilt(f"the voices program did not sign: {(signed.stderr or signed.stdout).strip()[-500:]}")
        os.chmod(scratch, 0o755)
        os.replace(scratch, binary)
    finally:
        if os.path.exists(scratch):
            os.unlink(scratch)
    return binary


def use_voices(udid, tool, *, simctl, limit):
    """One use of the system's voices on the booted simulator udid, by the voices program tool: the
    seconds until the voices' list came and their count, and the seconds until each language had its own
    voice; or no seconds and why."""
    answer = simctl("spawn", udid, str(tool), timeout=limit)
    if answer.returncode == 124:
        return {"seconds": None, "outcome": f"no answer in {limit} s"}
    listed = SPEECH_VOICES.search(answer.stdout or "")
    if answer.returncode != 0 or listed is None:
        detail = (answer.stderr or answer.stdout or "").strip()[-300:] or "no output"
        return {"seconds": None, "outcome": f"the voices program exited {answer.returncode}: {detail}"}
    found = {"seconds": float(listed["seconds"]), "count": int(listed["count"])}
    languages = LANGUAGES.search(answer.stdout)
    if languages is not None:
        found.update(languagesSeconds=float(languages["seconds"]), languages=int(languages["count"]),
                     languagesWithAVoice=int(languages["own"]))
    return found


def settle_voices(udid, *, simctl, tool, limit, boot_timeout, clock=time.monotonic):
    """Two uses of the voices on the booted template udid with a reboot between, and whether they settled
    it: what the record keeps as the template's `voices`. settled is True only when both uses answered.
    A reboot that fails leaves the template as it is, and the record says so; the caller shuts it down."""
    record = {"limit": limit, "settled": False, "firstUse": use_voices(udid, tool, simctl=simctl, limit=limit)}
    if record["firstUse"]["seconds"] is None:
        record["outcome"] = f"the first use gave no answer: {record['firstUse']['outcome']}"
        return record
    started = clock()
    for command, flags, timeout in (("shutdown", (), 300), ("boot", (), 120), ("bootstatus", ("-b",), boot_timeout)):
        rebooted = simctl(command, udid, *flags, timeout=timeout)
        if rebooted.returncode == 0:
            continue
        output = " ".join((rebooted.stderr or rebooted.stdout or "").split())
        if len(output) > 300:
            output = f"{output[:150]} [cut: {len(output) - 300} characters] {output[-150:]}"
        if isinstance(rebooted, lifecycle.SimctlTimeout):
            detail = f"reached its {rebooted.seconds} s limit"
        else:
            detail = f"exited {rebooted.returncode}: {output or 'no output'}"
        step = " ".join(("simctl", command, *flags))
        record["outcome"] = f"the reboot between the uses stopped when `{step}` {detail}"
        return record
    record["rebootSeconds"] = round(clock() - started, 1)
    record["secondUse"] = use_voices(udid, tool, simctl=simctl, limit=limit)
    if record["secondUse"]["seconds"] is None:
        record["outcome"] = f"the second use, after a reboot, gave no answer: {record['secondUse']['outcome']}"
        return record
    record["settled"] = True
    record["outcome"] = (f"settled: {record['firstUse']['count']} voices listed {record['firstUse']['seconds']} s into "
                         f"the first use and {record['secondUse']['seconds']} s into the second, after a reboot")
    return record


def warm(udid, runtime, *, simctl, devicectl=devicectl, stream=log_stream, boot_timeout=600,
         voiceover_limit=VOICEOVER_LIMIT, voices_limit=VOICES_LIMIT, tool=None, clock=time.monotonic,
         sleep=time.sleep, stretch=lambda: waiting.stretch_reading()["factor"]):
    """Warm the held, shut-down template udid on runtime; what the pool records of it.

    It raises WarmFailed when the boot fails or reaches its limit, or the guest's runtime build cannot
    be read. VoiceOver that stays silent past voiceover_limit, or a volume that cannot be set to 0,
    leaves the template booted and migrated but VoiceOver cold, and the record says so, as do sound
    cues that do not read off once switched off (cueSoundsOff). VoiceOver
    speaks through the Mac's own output device, so it starts only once speech.hold_mute has held the mute:
    MUTE_HELD readings of 0 in a row, counted once SpringBoard has published the volume, a reading with no
    answer neither counting nor breaking the run, within MUTE_LIMIT seconds of that; volumePublished says
    when SpringBoard published. The volume is read again each second while VoiceOver is on. voiceOverOff
    records whether devicectl confirmed VoiceOver off at the end: the setting is in the data container, so
    a clone of a template it did not confirm would boot with VoiceOver on. Whatever VoiceOver did, the system's
    voices are then used twice with a reboot between, each use within voices_limit, by tool, the voices
    program (voices_tool builds it when tool is None); `voices` records both uses and whether they
    settled the template. voiceover_limit stretches by stretch() (the host's load per core, at least 1), up to
    VOICEOVER_LIMIT, and a silent VoiceOver records what was observed in voiceOverObserved. The caller shuts the
    template down, however this ends."""
    started = clock()
    booted = simctl("boot", udid, timeout=120)
    if isinstance(booted, lifecycle.SimctlTimeout):
        raise WarmFailed(f"simctl boot reached its {booted.seconds} s limit")
    if booted.returncode:
        raise WarmFailed(f"simctl boot exited {booted.returncode}: {(booted.stderr or booted.stdout).strip()}")
    finished = simctl("bootstatus", udid, "-b", timeout=boot_timeout)
    if isinstance(finished, lifecycle.SimctlTimeout):
        raise WarmFailed(f"the boot did not finish within {finished.seconds} s")
    if finished.returncode:
        raise WarmFailed(f"simctl bootstatus exited {finished.returncode}: {finished.stderr.strip()}")
    record = {"bootSeconds": round(clock() - started, 1)}

    def query(*arguments):
        result = simctl(*arguments, timeout=120)
        if result.returncode:
            raise subprocess.CalledProcessError(result.returncode, ["simctl", *arguments], result.stdout, result.stderr)
        return result.stdout
    try:
        found = runtime_identity.runtime_for_device(udid, runtime, run=query)
    except runtime_identity.RuntimeIdentityUnavailable as error:
        raise WarmFailed(f"its runtime build could not be read: {error}") from None
    record.update(runtimeBuild=found["buildversion"], runtimeVersion=found["version"])
    start_voiceover(udid, record, simctl=simctl, devicectl=devicectl, stream=stream, voiceover_limit=voiceover_limit,
                    clock=clock, sleep=sleep, stretch=stretch)
    try:
        tool = tool or voices_tool()
    except ToolUnbuilt as error:
        record["voices"] = {"limit": voices_limit, "settled": False, "outcome": str(error)}
        return record
    record["voices"] = settle_voices(udid, simctl=simctl, tool=tool, limit=voices_limit, boot_timeout=boot_timeout,
                                     clock=clock)
    return record


def host_load():
    """The host's one-minute load average, or None when it cannot be read."""
    try: return round(os.getloadavg()[0], 1)
    except OSError: return None


def keep_silent_log(udid, text):
    """Write a silent VoiceOver's log where the next look finds it; its path, or None when it cannot be written."""
    try:
        SILENT_LOGS.mkdir(parents=True, exist_ok=True)
        path = SILENT_LOGS / f"{udid}-vot.log"
        path.write_text(text)
        return path
    except OSError:
        return None


def start_voiceover(udid, record, *, simctl, devicectl, stream, voiceover_limit, clock, sleep, stretch=lambda: 1):
    """Switch VoiceOver on until it speaks, muted and with its sound cues off, then off again, on the
    booted template udid, writing what happened into record (warm says what)."""
    # The mute leaves VoiceOver's sound cues audible; with the switch off they do not play at all, and
    # every member cloned from this template keeps it.
    written = simctl("spawn", udid, "defaults", "write", CUE_DOMAIN, CUE_KEY, "-bool", "false", timeout=30)
    read = simctl("spawn", udid, "defaults", "read", CUE_DOMAIN, CUE_KEY, timeout=30)
    record["cueSoundsOff"] = written.returncode == 0 and read.returncode == 0 and read.stdout.strip() == "0"
    if not record["cueSoundsOff"]:
        record["voiceOver"] = "not started: VoiceOver's sound cues could not be switched off"
        record["voiceOverOff"] = confirmed_off(devicectl, udid)
        return
    # Until SpringBoard publishes the volume it reads 0 and a mute does not last (vocaro/queuekeeper#54), so the
    # hold is the one a --voiceover run makes, through this warm-up's simctl and devicectl.
    try:
        hold = speech.hold_mute(
            udid, state_reader=devicectl_state(devicectl), sleep=sleep, clock=clock,
            publisher=lambda udid: speech.published(udid, run_command=simctl_run(simctl)))
    except RuntimeError as error:
        record["voiceOver"] = f"not started: {error}"
        record["voiceOverOff"] = confirmed_off(devicectl, udid)
        return
    unmuted = hold.unmuted
    record["volumePublished"] = round(hold.published, 1)
    with tempfile.TemporaryDirectory(prefix="pool-template-") as directory:
        path = Path(directory) / "vot.log"
        process = stream(udid, path)
        try:
            switched = clock()
            load_before = host_load()
            devicectl("settings", "voiceover", "--device", udid, "--enable")
            spoke, limit, factor = None, voiceover_limit, 1
            while spoke is None and clock() - switched < limit:
                sleep(1)
                factor = max(1, stretch())
                limit = min(voiceover_limit * factor, max(voiceover_limit, VOICEOVER_LIMIT))
                if SPEECH in path.read_text(errors="replace"):
                    spoke = round(clock() - switched, 1)
                volume = (reading(devicectl, udid, "audio") or {}).get("volume")
                if volume not in (0, None):
                    devicectl("settings", "audio", "--device", udid, "--volume", "0")
                    unmuted.append(volume)
        finally:
            devicectl("settings", "voiceover", "--device", udid, "--disable")
            waited, load_after = round(clock() - switched, 1), host_load()
            logged = path.read_text(errors="replace") if path.exists() else ""
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
    if spoke is None:
        kept = keep_silent_log(udid, logged)
        record["voiceOverObserved"] = (
            f"waited {waited} s of a limit of {round(limit)} s ({voiceover_limit} s stretched {factor:g} times, to at most "
            f"{max(voiceover_limit, VOICEOVER_LIMIT)} s); VoiceOver's log held {len(logged.splitlines())} lines, none of "
            f"them speech; one-minute load {load_before} when it was switched on and {load_after} when the wait ended"
            + (f"; the log is kept at {kept}" if kept else ""))
    off = confirmed_off(devicectl, udid)
    record["voiceOver"] = (f"spoke {spoke} s after it was switched on" if spoke is not None else
                           f"silent for {round(limit)} s, so it is not warmed") + \
        ("" if off else "; it could not be confirmed off")
    record["voiceOverWarmed"] = spoke is not None
    record["voiceOverOff"] = off
    if unmuted: record["unmuted"] = unmuted
