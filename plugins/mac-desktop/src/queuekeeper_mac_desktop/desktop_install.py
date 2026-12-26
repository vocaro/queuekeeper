"""Attended installation of a reviewed desktop broker inside a disposable guest.

This standalone script receives an independently approved payload hash. It does
not acquire permissions or install onto the host. Tests inject private paths and
a simulated launchd boundary; the command-line entry requires root.
"""
import argparse
import base64
import re
import time
import hashlib
import fcntl
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys

ROOT = Path("/Library/Application Support/Queuekeeper/Desktop")
STATE = Path("/private/var/db/queuekeeper-desktop")
SOCKET = Path("/private/var/run/queuekeeper-desktop")
LABEL = "org.queuekeeper.desktop-broker"
PLIST = Path("/Library/LaunchDaemons") / (LABEL + ".plist")
MODES = {"runner": 0o755, "service.py": 0o600, "bootstrap.py": 0o600, "config.json": 0o600}
PICKER_MODES = {"picker.app/Contents/Info.plist": 0o644,
                "picker.app/Contents/MacOS/qk-picker": 0o755,
                "picker.app/Contents/_CodeSignature/CodeResources": 0o644}
LIMIT = 32 * 1024 * 1024


def file_modes(config):
    if config["policy"]["mode"] == "picker":
        return {**MODES, **PICKER_MODES}
    return MODES


def subdirectories(modes):
    return sorted({str(parent) for name in modes for parent in Path(name).parents if parent != Path(".")},
                  key=lambda value: (len(Path(value).parts), value))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def approved(path, expected):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= LIMIT:
            raise ValueError("invalid service payload")
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT or digest(raw) != expected:
        raise ValueError("service payload digest mismatch")
    message = json.loads(raw)
    if not isinstance(message, dict) or set(message) not in (set(MODES), set(MODES) | set(PICKER_MODES)):
        raise ValueError("invalid service payload files")
    contents = {name: base64.b64decode(encoded, validate=True) for name, encoded in message.items()}
    config = json.loads(contents["config.json"])
    if set(contents) != set(file_modes(config)):
        raise ValueError("unexpected service payload for this profile")
    if config["policy"]["mode"] == "picker":
        manifest = config["pickerManifest"]
        hashes = {name.removeprefix("picker.app/"): digest(contents[name]) for name in PICKER_MODES}
        if manifest != {"version": "qk-picker-2", "bundle": "org.queuekeeper.guest-picker", "files": hashes}:
            raise ValueError("picker payload identity mismatch")
    if (digest(contents["runner"]) != config["runner"]["sha256"]
            or digest(contents["service.py"]) != config["serviceSha256"]
            or digest(contents["bootstrap.py"]) != config["bootstrapSha256"]):
        raise ValueError("service payload components differ from config")
    return contents, config


def safe_directory(path, owner, *, private=False):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != owner
            or info.st_mode & (0o077 if private else 0o022)):
        raise ValueError("unsafe installation directory")


def ancestors(path, owner, boundary=Path("/")):
    for parent in path.parents:
        safe_directory(parent, owner)
        if parent == boundary:
            return
    raise ValueError("installation path is outside its trusted boundary")


def write_new(path, data, mode):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode), "wb") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def daemon(config, root):
    return plistlib.dumps({"Label": LABEL, "ProgramArguments": [config["python"]["path"], "-I", "-S",
                                                            str(root / "service.py")],
                           "RunAtLoad": True, "KeepAlive": True,
                           "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
                           "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null"})


def install(contents, config, *, root, state, plist, owner, launch, boundary=Path("/")):
    for target in (root, state, plist):
        ancestors(target, owner, boundary)
        if target.exists() or target.is_symlink():
            raise ValueError("service installation already exists; use a fresh candidate")
    # The guest installer's umask takes others' access from mkdir's mode, and qk-test has to reach the runner.
    root.mkdir()
    root.chmod(0o755)
    state.mkdir(mode=0o700)
    modes = file_modes(config)
    for name in subdirectories(modes):
        (root / name).mkdir()
        (root / name).chmod(0o755)
    for name, data in contents.items():
        write_new(root / name, data, modes[name])
    write_new(plist, daemon(config, root), 0o644)
    launch("bootstrap", "system", str(plist))


def listening(socket, owner):
    try:
        info = (socket / "control.sock").lstat()
    except OSError:
        return False
    return stat.S_ISSOCK(info.st_mode) and info.st_uid == owner


def confirm(config, *, root, socket, owner, wait=60, clock=time.monotonic, sleep=time.sleep, run=subprocess.run):
    """Finish only once the service listens. launchd reports a service that exits at once as installed."""
    end = clock() + wait
    while not listening(socket, owner):
        if clock() >= end:
            result = run([config["python"]["path"], "-I", "-S", str(root / "service.py"), "check"],
                         capture_output=True, text=True, timeout=60)
            reason = result.stdout.strip()
            raise NotListening(reason if re.fullmatch(r"[a-z][a-z-]{1,63}", reason) else "unknown")
        sleep(1)


class NotListening(ValueError):
    """The installed service did not start; the message is its own fixed reason."""


def remove(contents, config, *, root, state, socket, plist, owner, launch, boundary=Path("/")):
    for target in (root, state, plist):
        ancestors(target, owner, boundary)
    safe_directory(root, owner)
    safe_directory(state, owner, private=True)
    modes = file_modes(config)
    directories = subdirectories(modes)
    if set(str(path.relative_to(root)) for path in root.rglob("*")) != set(modes) | set(directories):
        raise ValueError("unexpected installed service files")
    for name in directories:
        safe_directory(root / name, owner)
    for name, raw in {**contents, str(plist): daemon(config, root)}.items():
        path = root / name if name in modes else plist
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1
                or path.read_bytes() != raw):
            raise ValueError("installed service identity changed")
    # Fence a request already in flight before checking journal and stopping
    # launchd. A live workload or unresolved restoration refuses removal.
    with os.fdopen(os.open(state / "operation.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lease = state / "lease.json"
        known = {"lease.json", "login.json", "broker.lock", "operation.lock"}
        for path in state.iterdir():
            info = path.lstat()
            if path.name not in known or not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_mode & 0o077:
                raise ValueError("unexpected service journal file")
        if lease.exists() and json.loads(lease.read_bytes()).get("phase") != "restored":
            raise ValueError("service has an unresolved lease; discard the candidate or restore before removal")
        if launch("print", "system/" + LABEL, check=False):
            launch("bootout", "system/" + LABEL)
        if launch("print", "system/" + LABEL, check=False):
            raise ValueError("service stop could not be confirmed")
    if socket.exists():
        safe_directory(socket, owner)
        for entry in socket.iterdir():
            info = entry.lstat()
            if entry.name != "control.sock" or not stat.S_ISSOCK(info.st_mode) or info.st_uid != owner:
                raise ValueError("unexpected service socket")
            entry.unlink()
        socket.rmdir()
    for path in state.iterdir():
        path.unlink()
    state.rmdir()
    for name in modes:
        (root / name).unlink()
    for name in reversed(directories):
        (root / name).rmdir()
    root.rmdir()
    plist.unlink()


def installed(root, owner):
    """The installed files and the digest of the payload they came from, which is rebuilt from them."""
    safe_directory(root, owner)
    contents = {}
    with os.fdopen(os.open(root / "config.json", os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        config = json.loads(stream.read(LIMIT))
    for name in file_modes(config):
        with os.fdopen(os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            contents[name] = stream.read(LIMIT)
    payload = json.dumps({name: base64.b64encode(raw).decode("ascii") for name, raw in contents.items()},
                         sort_keys=True, separators=(",", ":"))
    return contents, config, digest(payload.encode("ascii"))


def replace(contents, config, sha256, previous, *, root, state, socket, plist, owner, launch, boundary=Path("/")):
    """Install over exactly the reviewed earlier service. One that an interrupted update already finished, or only
    removed, is completed; anything else is refused before it is touched."""
    options = dict(root=root, state=state, plist=plist, owner=owner, launch=launch, boundary=boundary)
    if root.exists() or root.is_symlink():
        ancestors(root, owner, boundary)
        old, old_config, found = installed(root, owner)
        if found == sha256: return
        if found != previous:
            raise ValueError("the installed service is not the reviewed earlier one")
        remove(old, old_config, socket=socket, **options)
    install(contents, config, **options)


def launch(*args, check=True):
    result = subprocess.run(["/bin/launchctl", *args], capture_output=True, timeout=20)
    if check and result.returncode:
        raise ValueError("launchd operation did not confirm success")
    return result.returncode == 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("install", "remove", "replace"))
    parser.add_argument("payload", type=Path)
    parser.add_argument("sha256")
    parser.add_argument("previous", nargs="?", help="with replace, the SHA-256 of the installed service's own payload")
    args = parser.parse_args()
    if (args.operation == "replace") != (args.previous is not None):
        parser.error("replace, and only replace, takes the earlier payload's SHA-256")
    try:
        if os.geteuid() != 0:
            raise ValueError("guest root approval is required")
        contents, config = approved(args.payload, args.sha256)
        options = dict(root=ROOT, state=STATE, plist=PLIST, owner=0, launch=launch)
        if args.operation != "remove":
            if args.operation == "install": install(contents, config, **options)
            else: replace(contents, config, args.sha256, args.previous, socket=SOCKET, **options)
            confirm(config, root=ROOT, socket=SOCKET, owner=0)
        else:
            remove(contents, config, socket=SOCKET, **options)
        print("desktop service operation completed")
        return 0
    except NotListening as error:
        print(f"the desktop service was installed but did not start: {error}", file=sys.stderr)
        return 2
    except (OSError, TypeError, KeyError, ValueError, subprocess.SubprocessError):
        print("desktop service operation refused; inspect the disposable candidate", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
