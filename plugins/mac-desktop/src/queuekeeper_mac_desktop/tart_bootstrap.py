"""Operator-reviewed offline artifacts for attended preparation of a managed VM."""
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import stat
import tempfile
import time

from . import tart_host as tart, tart_guest_copy

AGENT_PATH = "/Library/Application Support/Queuekeeper/tart-guest-agent"
DAEMON_NAME = "org.queuekeeper.tart-guest-rpc.plist"
FILES = {"agent": "tart-guest-agent", "python": "python.pkg", "xcode": "Xcode.xip"}
DESKTOP_FIRST_BOOT = "qk-desktop-first-boot-v1"
DESKTOP_FIRST_BOOT_BYTES = b"qk-desktop-first-boot-v1\n"
# The generated qk-test password goes in through the private bootstrap share, which is removed after the boot, and is
# kept on the parent Mac beside the candidate's record. No plan, receipt or log holds it.
DESKTOP_PASSWORD = "qk-test-password"
DESKTOP_PASSWORD_SUFFIX = ".desktop-password"
# A desktop guest's owner needs its administrator to grant Accessibility and Screen Recording. Its generated password
# travels and is kept the same way. A command-line guest's administrator password is still discarded.
ADMIN_PASSWORD = "qk-admin-password"
ADMIN_PASSWORD_SUFFIX = ".admin-password"
DESKTOP_PASSWORD_PATTERN = "[a-z]{4}(-[a-z]{4}){1,3}"
LICENSES = "xcode-licenses.json"
DESKTOP_FILES = {"desktop-service": "desktop-service.json", "desktop-installer": "install-desktop.py"}
ALL_FILES = FILES | DESKTOP_FILES
CLI_INSTALLER = "install-cli.sh"
CLI_SOURCE = Path(__file__).with_name("guest_first_boot") / CLI_INSTALLER
CLI_LAUNCHER = "Install Queuekeeper CLI.command"
CLI_LAUNCHER_SOURCE = CLI_SOURCE.with_name(CLI_LAUNCHER)
ROTATION_SOURCE = "rotate-admin.swift"
ROTATION_GENERATION = "qk-admin-setup-generation"
ROTATION_RECEIPT = "/Library/Application Support/Queuekeeper/qk-admin-rotation-v1"
ROTATION_POLICY = "guest-admin-rotation-v1"
AUTO_LOGIN_POLICY = "guest-admin-autologin-off-v1"
AUTO_LOGIN_MARKER = "qk-admin-autologin-off-v1"
AUTO_LOGIN_BYTES = (AUTO_LOGIN_MARKER + "\n").encode()
AUTO_LOGIN_EVIDENCE = {"sha256": hashlib.sha256(AUTO_LOGIN_BYTES).hexdigest(), "size": len(AUTO_LOGIN_BYTES)}
AUTO_LOGIN_STATUS = r"^([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]+ sysadminctl\[[0-9]+:[0-9]+\] )?Automatic login is OFF\.?$"
# A desktop guest signs in its own standard test account, and never another one.
DESKTOP_LOGIN_STATUS = AUTO_LOGIN_STATUS.replace("Automatic login is OFF", "Automatic login user: qk-test")
COPY_KEY = "copy-companion"
COPY_BINARY = tart_guest_copy.NAME
COPY_LAUNCHER = "Enable Queuekeeper Copy.command"
COPY_PROVENANCE = "qk-guest-copy-source.json"
COPY_FILES = {COPY_BINARY, COPY_LAUNCHER, COPY_PROVENANCE}
COPY_LAUNCHER_SOURCE = CLI_SOURCE.with_name(COPY_LAUNCHER)
# The upstream agent's RPC-only mode supports launchd. UserName drops the
# daemon to the dedicated standard account without requiring a GUI login.
DAEMON = plistlib.dumps({
    "Label": "org.queuekeeper.tart-guest-rpc", "ProgramArguments": [AGENT_PATH, "--run-rpc"],
    "UserName": "qk-test", "WorkingDirectory": "/Users/qk-test",
    "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin",
                             "HOME": "/Users/qk-test"},
    "RunAtLoad": True, "KeepAlive": True,
})


def approved(directory, profile, *, only=None):
    """Read only an operator-owned manifest and verify each local artifact, or just those that `only` names."""
    path = directory / "tart-baselines" / (profile + "-bootstrap.json")
    try:
        info = path.lstat()
        if (path.resolve(strict=True) != path or not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError()
        value = json.loads(path.read_text())
        if not isinstance(value, dict) or not {"agent"} <= set(value) <= set(ALL_FILES) | {COPY_KEY}:
            raise ValueError()
        if bool(set(value) & set(DESKTOP_FILES)) and not set(DESKTOP_FILES) <= set(value):
            raise ValueError()
        if only is not None: value = {key: value[key] for key in only}
        result = {}
        for key, entry in value.items():
            fields = {"path", "sha256"} | ({"sourceSha256"} if key == COPY_KEY else set())
            if (not isinstance(entry, dict) or set(entry) != fields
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
            if key == COPY_KEY:
                if entry["sourceSha256"] != tart_guest_copy.source_digest():
                    raise ValueError("copy companion source differs from the reviewed toolkit")
                tart_guest_copy.verify_executable(source)
            result[key] = dict(entry, size=before.st_size)
        if "xcode" in result and result["xcode"]["sha256"] in accepted_licenses(directory):
            result["xcode"]["licenseAccepted"] = True
        return result
    except (KeyError, OSError, ValueError):
        raise ValueError("approve private local bootstrap artifacts and their SHA-256 digests") from None


def private_text(path):
    """What an operator-owned private file says, or None when there is none."""
    try: descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError: return None
    with os.fdopen(descriptor) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError(f"{path.name} is not a private file of this account")
        return stream.read(1024 * 1024)


def write_private(path, text):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".private-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def accepted_licenses(directory):
    """The Xcode archives, by SHA-256, whose license the owner accepted with `qk farm vm license`."""
    text = private_text(directory / "tart-baselines" / LICENSES)
    if text is None: return {}
    try: value = json.loads(text)
    except ValueError: value = None
    if not isinstance(value, dict) or not all(re.fullmatch("[0-9a-f]{64}", key) for key in value):
        raise ValueError("the record of accepted Xcode licenses is unreadable")
    return value


def xcode_license(directory, profile, build, record=None):
    """Which Xcode archive the profile's VMs get and whether its license is accepted, accepting it when record names it."""
    entry = approved(directory, profile).get("xcode")
    if entry is None: raise ValueError("the profile has no approved Xcode archive")
    if record is not None:
        if record != entry["sha256"]: raise ValueError("the approved Xcode archive changed; review its license again")
        accepted = accepted_licenses(directory)
        accepted.setdefault(record, {"xcodeBuild": build, "acceptedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        write_private(directory / "tart-baselines" / LICENSES, json.dumps(accepted, indent=2) + "\n")
    return {"xcodeBuild": build, "xcodeSha256": entry["sha256"], "accepted": entry["sha256"] in accepted_licenses(directory)}


def desktop_password_path(directory, name, *, admin=False):
    return directory / "tart-baselines" / (name + (ADMIN_PASSWORD_SUFFIX if admin else DESKTOP_PASSWORD_SUFFIX))


def desktop_password(directory, name, *, create=False, admin=False):
    """The candidate's own qk-test password, or its administrator's, which its owner types in the guest; None without one."""
    path = desktop_password_path(directory, name, admin=admin)
    text = private_text(path)
    if text is None:
        if not create: return None
        # Eight letters, easy to type. The guest has no network, and whoever can reach it on this Mac can
        # read this file. An owner who wants a longer one writes up to four groups here before the first boot.
        letters = "abcdefghjkmnpqrstuvwxyz"
        text = "-".join("".join(secrets.choice(letters) for _ in range(4)) for _ in range(2)) + "\n"
        write_private(path, text)
    if not re.fullmatch(DESKTOP_PASSWORD_PATTERN, text.strip()):
        raise ValueError("the candidate's recorded desktop password is unreadable")
    return text.strip()


def private_artifact(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
            and not info.st_mode & 0o022 and info.st_size > 0)


def identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def cli_installer(files, *, license_accepted=False):
    """Bind the guest-side command to the exact reviewed offline artifacts."""
    desktop = DESKTOP_FIRST_BOOT in files
    names = (*FILES.values(), DAEMON_NAME, ROTATION_SOURCE, ROTATION_GENERATION)
    if AUTO_LOGIN_MARKER in files:
        names += (AUTO_LOGIN_MARKER,)
    if desktop:
        names += (*DESKTOP_FILES.values(), DESKTOP_FIRST_BOOT)
    if any(name not in files for name in names):
        raise ValueError("the CLI installer needs all three approved offline artifacts")
    checksums = "\n".join(f"{files[name]['sha256']}  {name}" for name in names)
    return (CLI_SOURCE.read_text().replace("@@CHECKSUMS@@", checksums)
            .replace("@@DESKTOP_SETUP@@", "1" if desktop else "0")
            .replace("@@LICENSE_ACCEPTED@@", "1" if license_accepted else "0")
            .replace("@@AUTO_LOGIN@@", "1" if AUTO_LOGIN_MARKER in files else "0")
            .replace("@@AUTO_LOGIN_STATUS@@", AUTO_LOGIN_STATUS)
            .replace("@@DESKTOP_LOGIN_STATUS@@", DESKTOP_LOGIN_STATUS).encode())


# The initial guest administrator's password, also in guest_first_boot/main.swift.
# It protects nothing: the installer replaces it before the guest is used.
SETUP_PASSWORD = "queuekeeper"


def cli_launcher(installer_sha256):
    """The Finder launcher checks the reviewed installer before invoking guest sudo."""
    return (CLI_LAUNCHER_SOURCE.read_text().replace("@@INSTALLER_SHA256@@", installer_sha256)
            .replace("@@SETUP_PASSWORD@@", SETUP_PASSWORD).encode())


def copy_materials(entry):
    return {
        COPY_LAUNCHER: COPY_LAUNCHER_SOURCE.read_text().replace("@@COPY_SHA256@@", entry["sha256"]).encode(),
        COPY_PROVENANCE: (json.dumps({"sourceSha256": entry["sourceSha256"], "companionSha256": entry["sha256"]},
                                    sort_keys=True) + "\n").encode(),
    }


def rotation_generation(generation):
    if not isinstance(generation, str) or not re.fullmatch("[0-9a-f]{64}", generation):
        raise ValueError("native setup requires the reviewed restored generation")
    return (generation + "\n").encode()


def public(artifacts, *, cli=False, desktop=False, generation=None):
    if desktop and (not cli or not set(DESKTOP_FILES) <= set(artifacts)):
        raise ValueError("provisioned desktop first boot requires the reviewed desktop service and installer")
    if cli and bool(set(artifacts) & set(DESKTOP_FILES)) != desktop:
        raise ValueError("desktop service first boot must be explicitly selected")
    if COPY_KEY in artifacts and not cli:
        raise ValueError("copy companion requires provisioned native CLI bootstrap")
    files = {ALL_FILES[key]: {"sha256": entry["sha256"], "size": entry["size"]}
             for key, entry in artifacts.items() if key != COPY_KEY} | {
                 DAEMON_NAME: {"sha256": hashlib.sha256(DAEMON).hexdigest(), "size": len(DAEMON)}
             }
    if cli:
        rotation = CLI_SOURCE.with_name(ROTATION_SOURCE).read_bytes()
        files[ROTATION_SOURCE] = {"sha256": hashlib.sha256(rotation).hexdigest(), "size": len(rotation)}
        binding = rotation_generation(generation)
        files[ROTATION_GENERATION] = {"sha256": hashlib.sha256(binding).hexdigest(), "size": len(binding)}
        files[AUTO_LOGIN_MARKER] = AUTO_LOGIN_EVIDENCE
        if desktop:
            files[DESKTOP_FIRST_BOOT] = {"sha256": hashlib.sha256(DESKTOP_FIRST_BOOT_BYTES).hexdigest(),
                                         "size": len(DESKTOP_FIRST_BOOT_BYTES)}
        installer = cli_installer(files, license_accepted=artifacts["xcode"].get("licenseAccepted", False))
        files[CLI_INSTALLER] = {"sha256": hashlib.sha256(installer).hexdigest(), "size": len(installer)}
        launcher = cli_launcher(files[CLI_INSTALLER]["sha256"])
        files[CLI_LAUNCHER] = {"sha256": hashlib.sha256(launcher).hexdigest(), "size": len(launcher)}
        if COPY_KEY in artifacts:
            entry = artifacts[COPY_KEY]
            files[COPY_BINARY] = {"sha256": entry["sha256"], "size": entry["size"]}
            files.update({name: {"sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}
                          for name, raw in copy_materials(entry).items()})
    return files


def valid_public(value):
    if (not isinstance(value, dict) or not {FILES["agent"], DAEMON_NAME} <= set(value)
            <= set(ALL_FILES.values()) | {DAEMON_NAME, CLI_INSTALLER, CLI_LAUNCHER, ROTATION_SOURCE, ROTATION_GENERATION, DESKTOP_FIRST_BOOT, AUTO_LOGIN_MARKER} | COPY_FILES):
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
    if set(value) & COPY_FILES and (not COPY_FILES <= set(value) or CLI_LAUNCHER not in value or CLI_INSTALLER not in value):
        return False
    rotation = {ROTATION_SOURCE, ROTATION_GENERATION}
    if set(value) & rotation and not rotation | {CLI_INSTALLER, CLI_LAUNCHER} <= set(value):
        return False
    if AUTO_LOGIN_MARKER in value and (value[AUTO_LOGIN_MARKER] != AUTO_LOGIN_EVIDENCE
                                      or not rotation | {CLI_INSTALLER, CLI_LAUNCHER} <= set(value)):
        return False
    if DESKTOP_FIRST_BOOT in value:
        if (desktop != set(DESKTOP_FILES.values()) or not {CLI_INSTALLER, CLI_LAUNCHER, *rotation} <= set(value)
                or value[DESKTOP_FIRST_BOOT] != {"sha256": hashlib.sha256(DESKTOP_FIRST_BOOT_BYTES).hexdigest(),
                                                "size": len(DESKTOP_FIRST_BOOT_BYTES)}):
            return False
    elif CLI_INSTALLER in value and desktop:
        return False
    if CLI_INSTALLER in value:
        # Historical evidence pins the script bytes that were offered; a newer
        # toolkit may ship a revised script, so require all base materials.
        return set(FILES.values()) <= set(value)
    return CLI_LAUNCHER not in value


def stage(artifacts, directory, *, cli=False, desktop=False, generation=None):
    """Copy verified bytes into an exclusive, otherwise empty private directory."""
    reviewed = public(artifacts, cli=cli, desktop=desktop, generation=generation)
    for key, entry in artifacts.items():
        source = Path(entry["path"])
        destination = directory / (COPY_BINARY if key == COPY_KEY else ALL_FILES[key])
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
        if key == COPY_KEY:
            destination.chmod(0o755)
            tart_guest_copy.verify_executable(destination)
    (directory / DAEMON_NAME).write_bytes(DAEMON)
    if cli:
        rotation = CLI_SOURCE.with_name(ROTATION_SOURCE).read_bytes()
        (directory / ROTATION_SOURCE).write_bytes(rotation)
        binding = rotation_generation(generation)
        (directory / ROTATION_GENERATION).write_bytes(binding)
        (directory / AUTO_LOGIN_MARKER).write_bytes(AUTO_LOGIN_BYTES)
        if desktop:
            (directory / DESKTOP_FIRST_BOOT).write_bytes(DESKTOP_FIRST_BOOT_BYTES)
        installer = cli_installer(reviewed, license_accepted=artifacts["xcode"].get("licenseAccepted", False))
        with (directory / CLI_INSTALLER).open("xb") as stream:
            stream.write(installer)
        launcher = directory / CLI_LAUNCHER
        with launcher.open("xb") as stream:
            stream.write(cli_launcher(hashlib.sha256(installer).hexdigest()))
        launcher.chmod(0o755)
        if COPY_KEY in artifacts:
            for name, raw in copy_materials(artifacts[COPY_KEY]).items():
                path = directory / name
                with path.open("xb") as stream:
                    stream.write(raw)
                if name == COPY_LAUNCHER:
                    path.chmod(0o755)
