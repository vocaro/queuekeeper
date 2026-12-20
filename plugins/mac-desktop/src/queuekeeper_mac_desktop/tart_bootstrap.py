"""Operator-reviewed offline artifacts for attended preparation of a managed VM."""
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import stat

from . import tart_host as tart

AGENT_PATH = "/Library/Application Support/Queuekeeper/tart-guest-agent"
DAEMON_NAME = "org.queuekeeper.tart-guest-rpc.plist"
FILES = {"agent": "tart-guest-agent", "python": "python.pkg", "xcode": "Xcode.xip"}
DESKTOP_FILES = {"desktop-service": "desktop-service.json", "desktop-installer": "install-desktop.py"}
ALL_FILES = FILES | DESKTOP_FILES
CLI_INSTALLER = "install-cli.sh"
CLI_SOURCE = Path(__file__).with_name("guest_first_boot") / CLI_INSTALLER
CLI_LAUNCHER = "Install Queuekeeper CLI.command"
CLI_LAUNCHER_SOURCE = CLI_SOURCE.with_name(CLI_LAUNCHER)
# The upstream agent's RPC-only mode supports launchd. UserName drops the
# daemon to the dedicated standard account without requiring a GUI login.
DAEMON = plistlib.dumps({
    "Label": "org.queuekeeper.tart-guest-rpc", "ProgramArguments": [AGENT_PATH, "--run-rpc"],
    "UserName": "qk-test", "WorkingDirectory": "/Users/qk-test",
    "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin",
                             "HOME": "/Users/qk-test"},
    "RunAtLoad": True, "KeepAlive": True,
})


def approved(directory, profile):
    """Read only an operator-owned manifest and verify each local artifact."""
    path = directory / "tart-baselines" / (profile + "-bootstrap.json")
    try:
        info = path.lstat()
        if (path.resolve(strict=True) != path or not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError()
        value = json.loads(path.read_text())
        if not isinstance(value, dict) or not {"agent"} <= set(value) <= set(ALL_FILES):
            raise ValueError()
        if bool(set(value) & set(DESKTOP_FILES)) and not set(DESKTOP_FILES) <= set(value):
            raise ValueError()
        result = {}
        for key, entry in value.items():
            if (not isinstance(entry, dict) or set(entry) != {"path", "sha256"}
                    or not isinstance(entry["path"], str) or not isinstance(entry["sha256"], str)
                    or not re.fullmatch("[0-9a-f]{64}", entry["sha256"])):
                raise ValueError()
            source = Path(entry["path"])
            if not source.is_absolute() or source.resolve(strict=True) != source:
                raise ValueError()
            with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
                before = os.fstat(stream.fileno())
                if not private_artifact(before) or (key == "desktop-service" and before.st_mode & 0o077):
                    raise ValueError()
                checksum = hashlib.sha256()
                remaining = before.st_size
                while remaining:
                    block = stream.read(min(remaining, 1024 * 1024))
                    if not block: raise ValueError()
                    checksum.update(block)
                    remaining -= len(block)
                if stream.read(1) or checksum.hexdigest() != entry["sha256"] or identity(before) != identity(os.fstat(stream.fileno())):
                    raise ValueError()
            result[key] = dict(entry, size=before.st_size)
        return result
    except (OSError, ValueError):
        raise ValueError("approve private local bootstrap artifacts and their SHA-256 digests") from None


def private_artifact(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
            and not info.st_mode & 0o022 and info.st_size > 0)


def identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def cli_installer(files):
    """Bind the guest-side command to the exact reviewed offline artifacts."""
    names = (*FILES.values(), DAEMON_NAME)
    if any(name not in files for name in names):
        raise ValueError("the CLI installer needs all three approved offline artifacts")
    checksums = "\n".join(f"{files[name]['sha256']}  {name}" for name in names)
    return CLI_SOURCE.read_text().replace("@@CHECKSUMS@@", checksums).encode()


def cli_launcher(installer_sha256):
    """The Finder launcher checks the reviewed installer before invoking guest sudo."""
    return CLI_LAUNCHER_SOURCE.read_text().replace("@@INSTALLER_SHA256@@", installer_sha256).encode()


def public(artifacts, *, cli=False):
    files = {ALL_FILES[key]: {"sha256": entry["sha256"], "size": entry["size"]}
             for key, entry in artifacts.items()} | {
                 DAEMON_NAME: {"sha256": hashlib.sha256(DAEMON).hexdigest(), "size": len(DAEMON)}
             }
    if cli:
        installer = cli_installer(files)
        files[CLI_INSTALLER] = {"sha256": hashlib.sha256(installer).hexdigest(), "size": len(installer)}
        launcher = cli_launcher(files[CLI_INSTALLER]["sha256"])
        files[CLI_LAUNCHER] = {"sha256": hashlib.sha256(launcher).hexdigest(), "size": len(launcher)}
    return files


def valid_public(value):
    if (not isinstance(value, dict) or not {FILES["agent"], DAEMON_NAME} <= set(value)
            <= set(ALL_FILES.values()) | {DAEMON_NAME, CLI_INSTALLER, CLI_LAUNCHER}):
        return False
    desktop = set(value) & set(DESKTOP_FILES.values())
    if desktop and desktop != set(DESKTOP_FILES.values()):
        return False
    if value[DAEMON_NAME] != {"sha256": hashlib.sha256(DAEMON).hexdigest(), "size": len(DAEMON)}:
        return False
    if not all(isinstance(entry, dict) and set(entry) == {"sha256", "size"}
               and isinstance(entry["sha256"], str) and re.fullmatch("[0-9a-f]{64}", entry["sha256"])
               and type(entry["size"]) is int and entry["size"] > 0 for entry in value.values()):
        return False
    if CLI_INSTALLER in value:
        # Historical evidence pins the script bytes that were offered; a newer
        # toolkit may ship a revised script, so only require its CLI materials.
        return not desktop and set(FILES.values()) <= set(value)
    return CLI_LAUNCHER not in value


def stage(artifacts, directory, *, cli=False):
    """Copy verified bytes into an exclusive, otherwise empty private directory."""
    for key, entry in artifacts.items():
        source = Path(entry["path"])
        destination = directory / ALL_FILES[key]
        with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as incoming:
            before = os.fstat(incoming.fileno())
            if not private_artifact(before) or before.st_size != entry["size"]:
                raise ValueError("bootstrap artifact changed before staging")
            with destination.open("xb") as outgoing:
                remaining = entry["size"]
                while remaining:
                    block = incoming.read(min(remaining, 1024 * 1024))
                    if not block: raise ValueError("bootstrap artifact truncated during staging")
                    outgoing.write(block)
                    remaining -= len(block)
            if (incoming.read(1) or identity(before) != identity(os.fstat(incoming.fileno()))
                    or tart.digest(destination) != entry["sha256"]):
                raise ValueError("bootstrap artifact changed during staging")
    (directory / DAEMON_NAME).write_bytes(DAEMON)
    if cli:
        installer = cli_installer(public(artifacts))
        with (directory / CLI_INSTALLER).open("xb") as stream:
            stream.write(installer)
        launcher = directory / CLI_LAUNCHER
        with launcher.open("xb") as stream:
            stream.write(cli_launcher(hashlib.sha256(installer).hexdigest()))
        launcher.chmod(0o755)
