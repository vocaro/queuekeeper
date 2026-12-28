"""Operator-attended native first boot of a newly restored Tart candidate."""
from contextlib import contextmanager
import hashlib
from pathlib import Path
import plistlib
import tempfile

from queuekeeper import processes

SOURCE = Path(__file__).with_name("guest_first_boot") / "main.swift"
COPY_WIRE = SOURCE.with_name("copy_wire.swift")


def source_digest():
    return hashlib.sha256(SOURCE.read_bytes() + b"\0" + COPY_WIRE.read_bytes()).hexdigest()
FIRST_BOOT_VERSION = "native-first-boot-3"
MANUAL_ROTATION_VERSION = "native-first-boot-2"
HISTORICAL_VERSION = "native-first-boot-1"
# The helper reads this exact version's standalone config layout and uses its
# config.json POSIX lock. An unknown Tart layout is not an eligible candidate.
TART_VERSION = "2.43.0"
# Less than the 7200 seconds admission allows, so that the stopped guest can also be recorded.
LIMIT = 6900
# What the window waits for from a person, by the name in the helper's fixed line. Each wait has main.swift's own
# limit, PersonWait.limit, after which the helper stops the guest.
PERSON_LIMIT = 900
NEEDS = {
    "window": "the VM's window to be in front with a US or ABC keyboard, so that the installer could open",
    "installer": "someone to open Install Queuekeeper CLI in the guest's Finder",
    "launcher": "the installer to start, which can need the administrator's password in guest Terminal",
    "consent": "an answer to macOS's permission question in the guest",
    "choice": "an answer in guest Terminal to the installer's question, 1 to continue or 2 to cancel",
    "password": "the qk-test password in guest Terminal",
    "refused": "someone to read in guest Terminal why the installer stopped, and to reopen it",
}


def approval(platform, installation, guest_os):
    try:
        host_major = int(platform["macOS"].split(".")[0])
        guest_major = int(guest_os.removeprefix("macos-").split(".")[0])
        if (min(host_major, guest_major) < 27 or platform["appleSilicon"] is not True
                or platform["virtualization"] is not True or installation["version"] != TART_VERSION
                or "--provisioning-opts" not in installation["runOptions"]):
            raise ValueError()
        return {"version": FIRST_BOOT_VERSION, "sourceSha256": source_digest()}
    except (KeyError, TypeError, ValueError, OSError):
        raise ValueError("native first boot needs macOS 27 or newer and the reviewed standalone Tart version") from None


@contextmanager
def built(expected):
    """A locally signed helper, with only the standard Virtualization entitlement."""
    source, wire = SOURCE.read_bytes(), COPY_WIRE.read_bytes()
    if expected != {"version": FIRST_BOOT_VERSION, "sourceSha256": hashlib.sha256(source + b"\0" + wire).hexdigest()}:
        raise ValueError("first-boot helper changed after review")
    with tempfile.TemporaryDirectory(prefix="qk-first-boot-") as temporary:
        directory = Path(temporary)
        swift = directory / "main.swift"
        entitlements = directory / "entitlements.plist"
        executable = directory / "first-boot"
        swift.write_bytes(source)
        copy_wire = directory / "copy_wire.swift"
        copy_wire.write_bytes(wire)
        entitlements.write_bytes(plistlib.dumps({"com.apple.security.virtualization": True}))
        commands = [
            (["/usr/bin/swiftc", "-target", "arm64-apple-macos27.0", str(swift), str(copy_wire), "-o", str(executable)], 120),
            (["/usr/bin/codesign", "--force", "--sign", "-", "--entitlements", str(entitlements), str(executable)], 60),
            (["/usr/bin/codesign", "--verify", "--strict", str(executable)], 60),
        ]
        for index, (command, timeout) in enumerate(commands):
            if processes.run(command, cwd=directory, log_path=directory / f"build-{index}.log", timeout=timeout):
                raise ValueError("could not build and verify the native first-boot helper")
        yield executable


def run(executable, candidate, materials):
    """The helper's argv contains paths only; the setup password is rotated in the guest. A ValueError says that a
    limit ended the boot and the guest is stopped."""
    log = executable.parent / "first-boot.log"
    # The guest's only writable share: empty file names that say how far setup got.
    status_folder = executable.parent / "status"
    status_folder.mkdir(mode=0o700, exist_ok=True)
    stopped = "qk-first-boot-stopped-v1"
    cancelled = {"qk-first-boot-interrupted-stopped-v1", "qk-first-boot-not-started-v1"}

    def said(known):
        try: found = [line for line in log.read_text().splitlines() if line in known]
        except OSError: return None
        return found[0] if len(found) == 1 else None

    def marker(): return said(cancelled | {stopped})

    def need(): return waits.get(said(waits))

    waits = {f"qk-first-boot-waiting-{name}-v1": words for name, words in NEEDS.items()}
    try:
        status = processes.run([str(executable), str(candidate), str(materials), str(status_folder)], cwd="/", log_path=log,
                               timeout=LIMIT, kill_after=60)
    except (processes.Interrupted, processes.TimedOut, processes.Unconfirmed) as error:
        # Only the helper can confirm that the VM never started or completed a
        # guest shutdown, and only supervision that the helper itself ended.
        if isinstance(error, processes.Unconfirmed) or marker() not in cancelled | {stopped}:
            raise processes.Unconfirmed("native first boot has no confirmed stop" + waiting(need())) from error
        if isinstance(error, processes.Interrupted): return 2
        raise ValueError(f"native first boot reached its limit of {LIMIT // 60} minutes{waiting(need())}; "
                         "the VM is stopped; restore a new candidate") from error
    observed = marker()
    if status == 0 and observed == stopped: return 0
    if status == 2 and observed in cancelled:
        if need() is None: return 2
        raise ValueError(f"nobody answered for {PERSON_LIMIT // 60} minutes{waiting(need())}; "
                         "the VM is stopped; restore a new candidate and stay near this Mac while it is set up")
    raise processes.Unconfirmed("native first boot has no confirmed stop" + waiting(need()))


def waiting(need):
    return f" while the setup waited for {need}" if need else ""
