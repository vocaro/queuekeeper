"""Operator-approved Tart baseline preparation and disposable qualification."""
import contextlib
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import pwd
import plistlib
import re
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import time
import uuid
import sys

from queuekeeper import farm_restart, isolated_wire as wire, offload_host as host, processes, remote, resources, slot_sources
from . import guest_desktop, tart_bootstrap, tart_host as tart, tart_runner, tart_provisioning, tart_picker, tart_desktop_service, tart_first_boot, tart_probe


FILES = ("config.json", "disk.img", "nvram.bin")
# What a suspended VM or one with a second disk layer has beside them.
SAVED_STATE = ("state.vzvmsave", "overlay.asif")
# How long an attended runner stage waits for the operator to sign in to the guest, in seconds.
PICKER_QUESTION_WAIT = 10  # for macOS to record that it asked
DESKTOP_LOGIN_WAIT = 900
# The service starts with the guest, before anyone signs in, so a longer silence is a fault in the guest.
SERVICE_ANSWER_WAIT = 180
SHA = re.compile(r"[0-9a-f]{64}")
# What a killed setup can leave running (Baselines.setup_program), and how long each signal gets to end it, in seconds.
GUEST_SERVICES = "/System/Library/Frameworks/Virtualization.framework/"
# A person works through Setup Assistant in this boot, so it has no shorter limit for each step.
ATTENDED_LIMIT = 3600
ATTENDED_WARNING = ("this boot holds the whole Mac, and nothing else starts there, until you shut the candidate down, "
                    f"for up to {ATTENDED_LIMIT // 60} minutes")
FIRST_BOOT_PROGRAM = re.compile(r"/qk-first-boot-[^/]+/first-boot$")
LEFTOVER_WAIT = 15
RESTORE_READER = '''import Foundation
import Virtualization
let semaphore = DispatchSemaphore(value: 0)
func report(_ result: Result<VZMacOSRestoreImage, Error>) {
    if case .success(let image) = result, image.isSupported {
        let version = image.operatingSystemVersion
        let data = try! JSONSerialization.data(withJSONObject: [
            "url": image.url.absoluteString, "build": image.buildVersion,
            "os": "\\(version.majorVersion).\\(version.minorVersion).\\(version.patchVersion)"])
        print(String(data: data, encoding: .utf8)!)
    }
    semaphore.signal()
}
if CommandLine.arguments[1] == "latest" {
    VZMacOSRestoreImage.fetchLatestSupported(completionHandler: report)
} else {
    VZMacOSRestoreImage.load(from: URL(fileURLWithPath: CommandLine.arguments[1]), completionHandler: report)
}
_ = semaphore.wait(timeout: .now() + 120)
'''


def label(value):
    return bool(host.environment_label(value))


def absolute(value):
    return isinstance(value, str) and value.startswith("/") and "\n" not in value


def recipe_at(directory, profile):
    """A host operator's explicit approval, never a project setting or command-line secret."""
    path = directory / "tart-baselines" / (profile + ".json")
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError("unsafe recipe")
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        raise ValueError("missing or unreadable operator baseline recipe") from None
    expected = {"contract", "capacity", "osBuild", "xcodeBuild", "xcodePath", "runnerPath", "runnerSha256",
                "runnerVersion", "accountState", "guiGrants", "template", "ipsw"}
    if not isinstance(value, dict) or not expected <= set(value) <= expected | {"desktop", "pickerArtifact", "desktopService", "firstBoot",
                                                                          "previousService"}:
        raise ValueError("invalid operator baseline recipe fields")
    value["contract"] = host.environment_contract("tart", value["contract"])
    fresh = host.environment_mode(value["contract"]) == host.FRESH_MODE
    state_valid = (value["accountState"] == "unknown" and value["guiGrants"] is None
                   if fresh and not value["contract"]["gui"] else value["accountState"] in ("signed-out", "pre-consent")
                   and isinstance(value["guiGrants"], list)
                   and all(grant in ("accessibility", "screen-capture", "automation") for grant in value["guiGrants"])
                   and len(set(value["guiGrants"])) == len(value["guiGrants"])
                   and not (value["guiGrants"] and (not value["contract"]["gui"] or value["accountState"] == "pre-consent")))
    if (type(value["capacity"]) is not int or value["capacity"] < 1 or
            not all(label(value[key]) for key in ("osBuild", "xcodeBuild", "runnerVersion")) or
            not all(absolute(value[key]) for key in ("xcodePath", "runnerPath")) or
            not isinstance(value["runnerSha256"], str) or not SHA.fullmatch(value["runnerSha256"]) or
            not state_valid or
            (value["template"] is not None and not label(value["template"]))):
        raise ValueError("invalid baseline recipe contract, tools, account state or grants")
    if value["runnerVersion"] in tart_runner.PACKAGED_RUNNER_VERSIONS and info.st_mode & 0o077:
        raise ValueError("the shipped runner requires a private mode-0600 operator recipe")
    if "desktop" in value: guest_desktop.protocol(value)
    if "desktopService" in value:
        if ("desktop" not in value or value["runnerVersion"] != tart_runner.RUNNER_VERSION
                or value["runnerPath"] != tart_runner.GUEST_PATH or info.st_mode & 0o077):
            raise ValueError("protected desktop service requires the current private desktop recipe; for a VM set up with an "
                             "earlier runner, update its recipe with tart_desktop_service update PROFILE")
        tart_desktop_service.approval(value["desktopService"])
        if "previousService" in value: tart_desktop_service.earlier(value)
        if value["desktop"]["mode"] == "picker":
            picker = value.get("pickerArtifact")
            if not picker or tart_picker.approved(picker)["version"] != tart_picker.PICKER_VERSION:
                raise ValueError("protected picker baseline needs the current command-capable picker artifact")
    elif "previousService" in value:
        raise ValueError("an earlier desktop service needs the one that replaces it")
    elif "desktop" in value and value["runnerVersion"] == tart_runner.RUNNER_VERSION:
        raise ValueError("approve the protected desktop service for the packaged desktop runner")
    if "pickerArtifact" in value:
        if (value.get("desktop", {}).get("mode") != "picker"
                or value["desktop"]["bundle"] != tart_picker.BUNDLE):
            raise ValueError("the packaged picker artifact requires its separate pre-consent desktop profile")
        tart_picker.approved(value["pickerArtifact"])
    if fresh and value["contract"]["gui"] and "desktop" not in value:
        raise ValueError("fresh-provisioning GUI needs an independently qualified desktop recipe")
    if "firstBoot" in value:
        first_boot = value["firstBoot"]
        if not fresh or value["contract"]["network"] != "none":
            raise ValueError("provisioned first boot requires an explicitly approved disconnected fresh-provisioning CLI or desktop recipe")
        if first_boot == "provisioned-desktop":
            if not value["contract"]["gui"] or "desktopService" not in value:
                raise ValueError("provisioned desktop first boot needs a separately approved protected GUI recipe")
        elif first_boot != "provisioned" or value["contract"]["gui"]:
            raise ValueError("provisioned first boot requires an explicitly approved disconnected fresh-provisioning CLI recipe; use provisioned-desktop for GUI")
    image = value["ipsw"]
    if image is not None and (not isinstance(image, dict) or set(image) != {"path", "sha256"} or
                              not absolute(image["path"]) or not isinstance(image["sha256"], str) or
                              not SHA.fullmatch(image["sha256"])):
        raise ValueError("approved IPSW needs an absolute path and independently checked SHA-256")
    if fresh and (image is None or value["runnerVersion"] not in tart_runner.PACKAGED_RUNNER_VERSIONS
                  or (value["contract"]["gui"] and value["runnerVersion"] == "qk-cli-3")
                  or value["runnerPath"] != tart_runner.GUEST_PATH):
        raise ValueError("fresh-provisioning requires the current pinned runner and an approved local IPSW")
    return value


def restore_image(selection, recipe):
    path = None
    if selection == "approved":
        image = recipe["ipsw"]
        if image is None: raise ValueError("no operator-approved IPSW")
        path = Path(image["path"])
        if not path.is_file() or tart.digest(path) != image["sha256"]:
            raise ValueError("approved IPSW digest mismatch")
    try:
        # Virtualization requires its entitlement on the process that reads the restore image.
        # Compile the fixed reader in private staging and sign only that temporary executable.
        with tempfile.TemporaryDirectory(prefix="qk-restore-reader-") as temporary:
            directory = Path(temporary)
            source = directory / "reader.swift"
            entitlements = directory / "entitlements.plist"
            executable = directory / "reader"
            source.write_text(RESTORE_READER)
            entitlements.write_bytes(plistlib.dumps({"com.apple.security.virtualization": True}))
            subprocess.run(["/usr/bin/swiftc", str(source), "-o", str(executable)],
                           capture_output=True, text=True, timeout=120, check=True)
            subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--entitlements",
                            str(entitlements), str(executable)],
                           capture_output=True, text=True, timeout=60, check=True)
            subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(executable)],
                           capture_output=True, text=True, timeout=60, check=True)
            result = subprocess.run([str(executable), str(path or "latest")],
                                    capture_output=True, text=True, timeout=150, check=True)
            found = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError("Apple compatible restore image could not be resolved") from None
    if (not isinstance(found, dict) or set(found) != {"url", "os", "build"} or not label(found["os"]) or
            not re.fullmatch(r"\d+(?:\.\d+){1,2}", found["os"]) or found["build"] != recipe["osBuild"] or
            recipe["contract"]["os"].removesuffix(".0") != ("macos-" + found["os"]).removesuffix(".0")):
        raise ValueError("restore image does not match the approved OS and build")
    if path is not None:
        if tart.digest(path) != recipe["ipsw"]["sha256"]: raise ValueError("approved IPSW changed")
        return {"path": str(path), "sha256": recipe["ipsw"]["sha256"], "os": found["os"], "build": found["build"],
                "size": path.stat().st_size}
    from urllib.parse import urlsplit
    address = urlsplit(found["url"])
    if (address.scheme != "https" or not address.hostname or
            not address.hostname.endswith((".apple.com", ".cdn-apple.com")) or
            address.username or address.password or address.query or address.fragment):
        raise ValueError("Apple restore image URL could not be pinned safely")
    return found


def vm_files(path, *, deadline=None):
    """Only independently writable standalone disks. Never follow a link into another guest."""
    if path.is_symlink() or not path.is_dir(): raise ValueError("baseline must be a local VM directory")
    facts = []
    for name in FILES:
        file = path / name
        before = file.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError("baseline has linked or unsupported VM files")
        digest = tart.digest(file, deadline=deadline)
        after = file.lstat()
        if (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("baseline changed during inspection")
        facts.append([name, before.st_dev, before.st_ino, before.st_size, digest])
    if any((path / name).exists() for name in SAVED_STATE):
        raise ValueError("baseline must be stopped and use a standalone disk")
    if len({fact[1] for fact in facts} | {path.stat().st_dev}) != 1:
        raise ValueError("baseline files must share one volume")
    return facts


def file_stamps(path):
    """What a write to a VM's files cannot leave as it was: each one's device, inode, size and times of change, by which
    vm_files tells that a file held still while it read it. None for a VM that vm_files would refuse unread. The
    directory's own times are left out, since Tart sets them whenever it opens the VM."""
    if path.is_symlink() or any((path / name).exists() for name in SAVED_STATE): return None
    try: found = [(path / name).lstat() for name in FILES]
    except OSError: return None
    if not all(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 for info in found): return None
    return [(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) for info in found]


def fingerprint(facts, disk):
    """One generation of a VM's files. `disk` names their volume: its UUID, or the device number under which an
    earlier record was made. The current device number can change at any restart."""
    return tart.plan_id([[name, disk, *rest] for name, _, *rest in facts])


def apfs_volume(path):
    """Read the filesystem of the actual VM storage, without mounting or modifying it."""
    try:
        output = subprocess.run(["/bin/df", "-P", str(path)], check=True, capture_output=True,
                                text=True, timeout=10, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}).stdout
        rows = output.splitlines()
        if len(rows) != 2:
            return False
        device = rows[1].split(maxsplit=1)[0]
        if not re.fullmatch(r"/dev/disk[0-9]+(?:s[0-9]+)*", device):
            return False
        result = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", device],
                                check=True, capture_output=True, timeout=10)
        facts = plistlib.loads(result.stdout)
        return facts.get("FilesystemType") == "apfs"
    except (AttributeError, IndexError, OSError, ValueError, subprocess.SubprocessError, plistlib.InvalidFileException):
        return False


def volume_identity(path):
    """The APFS volume UUID, which survives a change in the kernel's device number."""
    output = subprocess.run(["/bin/df", "-P", str(path)], check=True, capture_output=True,
                            text=True, timeout=10, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}).stdout
    rows = output.splitlines()
    if len(rows) != 2: raise ValueError("cannot establish the APFS volume identity")
    device = rows[1].split(maxsplit=1)[0]
    if not re.fullmatch(r"/dev/disk[0-9]+(?:s[0-9]+)*", device):
        raise ValueError("cannot establish the APFS volume identity")
    found = plistlib.loads(subprocess.run(["/usr/sbin/diskutil", "info", "-plist", device],
                                         check=True, capture_output=True, timeout=10).stdout)
    if found.get("FilesystemType") != "apfs" or not isinstance(found.get("VolumeUUID"), str):
        raise ValueError("cannot establish the APFS volume identity")
    return {"uuid": str(uuid.UUID(found["VolumeUUID"])), "internal": found.get("Internal") is True,
            "mount": found.get("MountPoint")}


def path_evidence(path, *, directory):
    """The concrete private object and its volume. Do not follow an aliased ancestor."""
    before = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (path.resolve() != path or not kind(before.st_mode) or before.st_uid != os.getuid()
            or before.st_mode & 0o077 or (not directory and before.st_nlink != 1)):
        raise ValueError("the preserved setup object is not private and unaliased")
    volume = volume_identity(path)
    after = path.lstat()
    if before != after: raise ValueError("the preserved setup object changed during inspection")
    return {"device": before.st_dev, "inode": before.st_ino, "volume": volume, "uid": before.st_uid,
            "birth": before.st_birthtime, "mtime": before.st_mtime_ns, "ctime": before.st_ctime_ns}


def same_object(earlier, current, *, unchanged=True):
    """The kernel device numbers are only observations. Require the same stable volume and object."""
    return (isinstance(earlier, dict) and set(earlier) == set(current)
            and all(earlier[key] == current[key] for key in current
                    if key != "device" and (unchanged or key not in ("mtime", "ctime"))))


class GuestAgentUnavailable(ValueError):
    pass


class GuestPrerequisiteUnavailable(ValueError):
    pass


class GuestStopUncertain(ValueError):
    pass


class Baselines:
    def __init__(self, registry, home):
        self.registry = registry
        self.journal = host.BaselineJournal(registry)
        self.home = home
        self.tool = tart.Tart(registry.path.parent, home)
        self.storage = Path(os.environ.get("TART_HOME") or home / ".tart")
        if not self.storage.is_absolute() or self.storage.is_symlink():
            raise ValueError("Tart storage must be a local absolute directory")
        self.vms = self.storage / "vms"
        if self.vms.is_symlink(): raise ValueError("Tart VM storage must not be a symlink")
        self.volumes = {}
        # Each VM whose files this process read in full: their stamps then (file_stamps) and what vm_files found.
        self.read = {}

    def volume(self, path):
        """The UUID of the APFS volume holding `path`, or None when it cannot be established. A device number
        names one volume until the next restart, so one command reads each volume once."""
        device = path.stat().st_dev
        if device not in self.volumes:
            try: self.volumes[device] = volume_identity(path)["uuid"]
            except (OSError, ValueError, IndexError, subprocess.SubprocessError): self.volumes[device] = None
        return self.volumes[device]

    def clone_storage(self, source=None):
        """A fresh local copy uses Tart's temporary and VM directories on the same APFS volume."""
        location = self.storage
        while not location.exists() and location != location.parent:
            location = location.parent
        if not apfs_volume(location):
            raise ValueError("fresh-provisioning requires verified local APFS storage for copy-on-write clones")
        device = location.stat().st_dev
        paths = [self.vms, self.storage / "tmp"]
        if source:
            paths.append(self.vm(source))
        for path in paths:
            if path.is_symlink() or path.exists() and path.stat().st_dev != device:
                raise ValueError("fresh-provisioning Tart directories must share one local APFS volume")
        return location

    def vm(self, name):
        if not label(name): raise ValueError("invalid local Tart VM name")
        return self.vms / name

    def cli(self, installation, *words, timeout=60):
        try:
            found = subprocess.run([installation["executable"], *words], stdin=subprocess.DEVNULL,
                                   capture_output=True, text=True, timeout=timeout, check=True,
                                   env={**os.environ, "TART_HOME": str(self.storage), "TART_NO_AUTO_PRUNE": ""})
            return found.stdout.strip()
        except subprocess.CalledProcessError as error:
            if "baseline-probe" in words:
                raise ValueError(tart_runner.refusal(error.stderr or "")) from None
            raise ValueError("Tart " + words[0] + " did not confirm success") from None
        except (OSError, subprocess.SubprocessError):
            raise ValueError("Tart " + words[0] + " did not confirm success") from None

    def info(self, installation, name, *, timeout=60):
        try: value = json.loads(self.cli(installation, "get", name, "--format", "json", timeout=timeout))
        except ValueError: raise ValueError("VM missing or incompatible with Tart") from None
        if (not isinstance(value, dict) or value.get("OS") != "darwin" or value.get("State") != "stopped" or
                value.get("Running") is not False or type(value.get("Memory")) is not int):
            raise ValueError("source must be a stopped macOS VM")
        return value

    def inspect(self, installation, name, *, timeout=300, reuse=False):
        """The stopped VM's identity, from its files read in full, which takes over half a minute for a macOS VM. With
        reuse, files this process already read, and whose stamps are the same since, are not read again."""
        deadline = time.monotonic() + timeout
        self.info(installation, name, timeout=min(60, timeout))
        path = self.vm(name)
        stamps = file_stamps(path)
        kept = self.read.get(name) if reuse else None
        if stamps is not None and kept is not None and kept[0] == stamps:
            facts = kept[1]
        else:
            self.read.pop(name, None)
            facts = vm_files(path, deadline=deadline)
            if stamps is not None and file_stamps(path) == stamps: self.read[name] = stamps, facts
        identity = self.identify(name, facts)
        remaining = deadline - time.monotonic()
        if remaining <= 0: raise TimeoutError("Tart baseline inspection timed out")
        self.info(installation, name, timeout=min(60, remaining))
        return identity

    def identify(self, name, facts):
        """The generation of these files, under the name for their volume that this VM's records use."""
        origin = self.read_origin(name)
        if origin and self.managed_origin(name, origin.get("profile")):
            # A record that gained its volume later keeps the device number its history was made with.
            return fingerprint(facts, origin.get("device", origin["volume"]) if "volume" in origin
                               else origin["directory"][0])
        current = fingerprint(facts, facts[0][1])
        # An imported template qualified before volumes were recorded stays valid until its device number changes.
        if any(item["provider"] == "tart" and item["source"] == name and item["baselineId"] == current
               for item in self.registry.read()["registrations"]):
            return current
        volume = self.volume(self.vm(name))
        return fingerprint(facts, volume) if volume else current

    def plan(self, request):
        profile, selection, source = request["profile"], request["ipsw"], request["template"]
        data = self.registry.read()
        item = self.registry.find(data, ("tart", profile))
        plan = {"parentId": self.registry.parent, "profile": profile, "selection": selection,
                "template": source, "storage": str(self.storage)}
        source_origin = {}
        if source and label(source) and not selection and self.origin_path(source).exists():
            try:
                path = self.origin_path(source)
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise ValueError()
                source_origin = json.loads(path.read_text())
                if not isinstance(source_origin, dict): raise ValueError()
            except (OSError, ValueError):
                return dict(plan, action="pending", reason="managed candidate provenance is unreadable")
            if source_origin.get("setupCredentialPolicy") in (tart_bootstrap.ROTATION_POLICY, tart_bootstrap.AUTO_LOGIN_POLICY):
                # A managed known-password candidate cannot be re-imported with
                # different approvals or promoted through strict preparation.
                if source_origin.get("profile") != profile:
                    return dict(plan, action="pending", reason="setup-password candidate is bound to its original profile")
        if source in data.get("baselineQuarantines", {}):
            return dict(plan, action="pending", reason="the interrupted candidate is quarantined and cannot be qualified")
        try: recipe = recipe_at(self.registry.path.parent, profile)
        except ValueError as error: return dict(plan, action="pending", reason=str(error))
        if recipe["runnerVersion"] in tart_runner.RETIRED_RUNNER_VERSIONS:
            return dict(plan, action="pending", reason="build and approve the current shipped CLI runner; the earlier observer is retired")
        plan["mode"] = host.environment_mode(recipe["contract"])
        fresh = plan["mode"] == host.FRESH_MODE
        if source_origin.get("setupCredentialPolicy") in (tart_bootstrap.ROTATION_POLICY, tart_bootstrap.AUTO_LOGIN_POLICY) and (
                not fresh or recipe.get("firstBoot") not in ("provisioned", "provisioned-desktop")):
            return dict(plan, action="pending", reason="setup-password candidate requires its reviewed native fresh-provisioning recipe")
        if fresh:
            plan.update(provisioningPolicy=tart_provisioning.policy(recipe))
            if recipe["contract"].get("systemKeychain"):
                plan["systemKeychain"] = recipe["contract"]["systemKeychain"]
                plan["keychainDiagnosticSha256"] = tart_runner.keychain_diagnostic_digest()
            if request.get("prepare") or selection == "latest":
                return dict(plan, action="pending", reason="fresh-provisioning requires --from-ipsw approved, followed by supervised preparation")
        plan.update(recipeId=tart.plan_id(recipe), registrationRevision=item["revision"] if item else None,
                    network=recipe["contract"]["network"], accountState=recipe["accountState"],
                    guiGrants=recipe["guiGrants"], osBuild=recipe["osBuild"], xcodeBuild=recipe["xcodeBuild"],
                    xcodePath=recipe["xcodePath"], runnerVersion=recipe["runnerVersion"], runnerSha256=recipe["runnerSha256"])
        if "desktop" in recipe: plan["desktop"] = recipe["desktop"]
        if recipe.get("firstBoot") == "provisioned-desktop" and request.get("stage"):
            plan["attendedDesktopStage"] = True
        if item and item.get("doctorReplacement"):
            return dict(plan, action="pending", reason="registration has a pending doctor replacement")
        if plan["network"] != "none":
            return dict(plan, action="pending", reason="a VM has no network, so the approved recipe's network must be none")
        if request.get("network") not in (None, plan["network"]):
            return dict(plan, action="pending", reason="requested network differs from the operator's approved recipe")
        if (item and item["verifiedAt"] and item["source"] == source and
                item["contract"].get("systemKeychain") != recipe["contract"].get("systemKeychain")):
            return dict(plan, action="pending", reason="prepare a separate candidate before changing a verified keychain policy")
        if item and item["source"] == source and (item["capacity"] != recipe["capacity"] or any(
                value is not None and value != recipe["contract"].get(key) for key, value in item["contract"].items())):
            return dict(plan, action="pending", reason="recipe differs from the registered profile contract or capacity")
        tool = self.tool.plan({**request, "network": plan["network"], "install": False})
        if tool["action"] != "use-existing":
            return dict(plan, action="pending", reason=tool["reason"])
        installation = tool["installation"]
        plan.update(installation=installation, platform=tool["platform"])
        if recipe.get("firstBoot") in ("provisioned", "provisioned-desktop") and (selection is not None or request.get("bootstrap")):
            try:
                plan["firstBoot"] = tart_first_boot.approval(tool["platform"], installation, recipe["contract"]["os"])
                if recipe.get("firstBoot") == "provisioned-desktop":
                    plan["desktopFirstBoot"] = True
            except ValueError as error:
                return dict(plan, action="pending", reason=str(error))
        if data.get("baselineSetups"):
            return dict(plan, action="pending", reason="an interrupted baseline setup needs operator recovery",
                        setupResources=sorted(data["baselineSetups"]))
        placement = host.environment_placement(data)
        if refusal := host.environment_cost_refusal(placement, "tart", profile):
            return dict(plan, action="pending", reason=refusal[1])
        cost = placement["profiles"]["tart:" + profile]
        if recipe["capacity"] > placement["vmCount"]:
            return dict(plan, action="pending", reason="profile exceeds the operator's VM count")
        if cost["diskGiB"] > 65535:
            return dict(plan, action="pending", reason="profile disk budget exceeds Tart's supported size")
        volume = self.storage if self.storage.exists() else self.home
        if fresh:
            try: volume = self.clone_storage(source)
            except ValueError as error: return dict(plan, action="pending", reason=str(error))
        if shutil.disk_usage(volume).free < (cost["diskGiB"] + placement["diskMarginGiB"]) * (1 << 30):
            return dict(plan, action="pending", reason="insufficient disk space in Tart storage")
        plan.update(cost=cost, capacity=recipe["capacity"], expectedContract=recipe["contract"])
        if selection is not None:
            image = restore_image(selection, recipe)
            # The disk and the restore image can coexist during creation. Budget both.
            restore_bytes = image.get("size", cost["diskGiB"] * (1 << 30))
            if shutil.disk_usage(volume).free < (cost["diskGiB"] + placement["diskMarginGiB"]) * (1 << 30) + restore_bytes:
                return dict(plan, action="pending", reason="insufficient disk space for baseline and restore image")
            major = lambda version: int(version.split(".")[0])
            supports = (major(tool["platform"]["macOS"]) >= 27 and major(image["os"]) >= 27 and
                        "--provisioning-opts" in installation["runOptions"])
            plan.update(image=image, firstBootAvailable=supports, provisioning="attended",
                        reason="enter the test-only credentials and prepare tools inside the guest")
            if item and item["leases"]: return dict(plan, action="pending", reason="profile has active reservations")
            name = "qk-base-" + profile + "-" + tart.plan_id({"image": image, "recipe": plan["recipeId"], "cost": cost})[:16]
            plan["candidate"] = name
            owned = self.managed_origin(name, profile)
            if owned and owned.get("image") == image and owned["recipeId"] == plan["recipeId"]:
                if fresh:
                    try: self.fresh_evidence(name, profile, recipe, installation,
                                             self.inspect(installation, name), staged=False)
                    except ValueError as error: return dict(plan, action="pending", reason=str(error))
                return dict(plan, action="attended", template=name)
            if self.vm(name).exists() or self.origin_path(name).exists():
                return dict(plan, action="pending", reason="managed candidate ownership is uncertain")
            return dict(plan, action="create")
        if source != recipe["template"]:
            return dict(plan, action="pending", reason="template is awaiting operator approval in the recipe")
        if item and item["leases"]: return dict(plan, action="pending", reason="profile has active reservations")
        if not self.vm(source).is_dir(): return dict(plan, action="pending", reason="stopped template is missing")
        info = self.info(installation, source)
        if info["Memory"] > cost["memoryGiB"] * 1024:
            return dict(plan, action="pending", reason="template exceeds the approved memory budget")
        if self.vm(source).joinpath("disk.img").stat().st_size > cost["diskGiB"] * (1 << 30):
            return dict(plan, action="pending", reason="template disk exceeds the approved disk budget")
        if "exec" not in installation.get("baselineCommands", []):
            return dict(plan, action="pending", reason="Tart guest command support is missing")
        if not {"--no-graphics", "--no-clipboard", "--no-audio", "--no-usb-accessories"} <= set(installation.get("baselineRunOptions", [])):
            return dict(plan, action="pending", reason="Tart lacks guest isolation switches")
        identity = self.inspect(installation, source)
        plan["baselineId"] = identity
        if fresh:
            try:
                if self.awaits_service(source, profile, recipe):
                    if not request.get("stage"):
                        return dict(plan, action="pending", reason="the VM still has its earlier desktop service; "
                                    f"review --prepare-runner {source} --plan to replace it")
                    before = tart_desktop_service.earlier(recipe)
                    proof, materials = self.fresh_evidence(source, profile, before, installation, identity, staged=False)
                    if tart_bootstrap.desktop_password(self.registry.path.parent, source, admin=True) is None:
                        raise ValueError("replacing the desktop service needs the VM's recorded qk-admin password, "
                                         "which is missing; prepare a new candidate")
                    materials = tart_desktop_service.replacement_materials(self.registry.path.parent, profile, recipe, materials)
                    plan["replacesService"] = {"payloadSha256": before["desktopService"]["payloadSha256"],
                                               "runnerVersion": before["runnerVersion"]}
                else:
                    proof, materials = self.fresh_evidence(source, profile, recipe, installation, identity,
                                                           staged=not (request.get("stage") or request.get("bootstrap")))
            except ValueError as error:
                return dict(plan, action="pending", reason=str(error))
            plan.update(provisioningId=proof, bootstrapArtifacts=materials)
            if request.get("stage") and not materials:
                return dict(plan, action="pending", reason="complete the reviewed attended --prepare-bootstrap first")
        if request.get("stage") or request.get("bootstrap"):
            if not self.managed_origin(source, profile):
                return dict(plan, action="pending", reason="guest preparation requires a QK-owned stopped candidate")
            using = [registration for registration in data["registrations"] if registration["provider"] == "tart"
                     and registration["source"] == source and registration["verifiedAt"]]
            if using and "replacesService" not in plan:
                return dict(plan, action="pending", reason="prepare a separate candidate before modifying a ready baseline")
            if any(registration["leases"] or registration.get("doctorReplacement") for registration in using):
                return dict(plan, action="pending", reason="a profile is running tests from this VM")
            if (recipe["runnerVersion"] not in tart_runner.PACKAGED_RUNNER_VERSIONS or recipe["runnerPath"] != tart_runner.GUEST_PATH
                    or plan["network"] != "none" or (recipe["contract"]["gui"] and "desktop" not in recipe)):
                return dict(plan, action="pending", reason="runner staging requires a pinned runner and a disconnected CLI or desktop profile")
            if request.get("bootstrap"):
                if "firstBoot" in plan:
                    origin = self.managed_origin(source, profile)
                    events = origin["freshProvisioning"]["events"]
                    if len(events) != 1 or events[0]["phase"] != "restored":
                        return dict(plan, action="pending", reason="native first boot requires a never-booted managed candidate")
                if "--dir" not in installation["runOptions"]:
                    return dict(plan, action="pending", reason="Tart lacks the attended read-only directory delivery option")
                try:
                    host_major = int(tool["platform"]["macOS"].split(".")[0])
                    guest_major = int(recipe["contract"]["os"].removeprefix("macos-").split(".")[0])
                except (KeyError, TypeError, ValueError):
                    return dict(plan, action="pending", reason="cannot confirm macOS compatibility for offline bootstrap")
                if min(host_major, guest_major) < 13:
                    return dict(plan, action="pending", reason="offline directory delivery requires macOS 13 or newer on host and guest; use attended manual preparation")
                if self.bootstrap_path(source).exists() or self.bootstrap_path(source).is_symlink():
                    return dict(plan, action="pending", reason="offline staging directory needs operator reconciliation")
                try:
                    artifacts = tart_bootstrap.approved(self.registry.path.parent, profile)
                except ValueError as error:
                    return dict(plan, action="pending", reason=str(error))
                if "firstBoot" in plan and "xcode" in artifacts and not artifacts["xcode"].get("licenseAccepted"):
                    # Otherwise the guest would hold the whole Mac while its installer asks.
                    return dict(plan, action="pending", reason="accept the license of this Xcode archive first, once for "
                                f"all its VMs, with: qk farm vm license {profile} --host MAC; then review a new plan")
                try:
                    files = tart_bootstrap.public(artifacts, cli="firstBoot" in plan, desktop=plan.get("desktopFirstBoot", False),
                                                  generation=identity)
                    tart_desktop_service.verify_materials(recipe, files)
                except ValueError as error:
                    return dict(plan, action="pending", reason=str(error))
                if fresh and not tart_provisioning.materials_valid(files):
                    return dict(plan, action="pending", reason="fresh-provisioning requires approved offline agent, Python and Xcode artifacts")
                required = sum(entry["size"] for entry in files.values())
                storage = self.tool.root if self.tool.root.exists() else self.registry.path.parent
                if shutil.disk_usage(storage).free < required + (cost["diskGiB"] + placement["diskMarginGiB"]) * (1 << 30):
                    return dict(plan, action="pending", reason="insufficient disk space for offline bootstrap artifacts")
                reason = ("native first boot starts immediately on this Mac after apply; Command-V host text is enabled for this setup window and can be turned off in its toolbar; initial qk-admin login is automatic; open the reviewed CLI installer using the disposable setup password; verified automatic-login disablement and password rotation are required before qualification; "
                          f"it holds the whole Mac, and shuts the VM down when it waits {tart_first_boot.PERSON_LIMIT // 60} minutes for a person"
                          if "firstBoot" in plan else "attended guest setup on this Mac; shut down the candidate when finished; " + ATTENDED_WARNING)
                if "firstBoot" in plan:
                    plan["xcodeLicense"] = "accepted by the owner for this Xcode archive"
                if tart_bootstrap.COPY_KEY in artifacts:
                    copy = artifacts[tart_bootstrap.COPY_KEY]
                    plan["copyCompanion"] = {"sourceSha256": copy["sourceSha256"], "sha256": copy["sha256"]}
                return dict(plan, action="bootstrap", artifacts=files, reason=reason)
            try:
                artifact = self.runner_artifact(recipe)
            except (OSError, ValueError):
                return dict(plan, action="pending", reason="build the pinned runner artifact on this Mac and approve its digest")
            if "pickerArtifact" in recipe:
                try:
                    tart_picker.payload(recipe["pickerArtifact"])
                except (OSError, ValueError, subprocess.SubprocessError):
                    return dict(plan, action="pending", reason="build and approve the intact signed picker artifact")
                plan["pickerManifestId"] = tart.plan_id(recipe["pickerArtifact"]["manifest"])
            origin = self.managed_origin(source, profile)
            if not origin:
                return dict(plan, action="pending", reason="managed candidate ownership changed")
            try:
                tart_desktop_service.verify_materials(recipe, plan["bootstrapArtifacts"] if "replacesService" in plan
                                                      else origin.get("bootstrapArtifacts"))
            except ValueError as error:
                return dict(plan, action="pending", reason=str(error))
            if "bootstrapArtifacts" in origin and not tart_bootstrap.valid_public(origin["bootstrapArtifacts"]):
                return dict(plan, action="pending", reason="offline bootstrap evidence is incomplete; review a new attended bootstrap")
            manifest = self.registry.path.parent / "tart-baselines" / (profile + "-bootstrap.json")
            if (manifest.exists() or manifest.is_symlink()) and not origin.get("bootstrapArtifacts"):
                return dict(plan, action="pending", reason="complete the approved attended --prepare-bootstrap before staging")
            if fresh:
                plan["keychainDiagnosticSha256"] = tart_runner.keychain_diagnostic_digest()
            if "replacesService" in plan:
                return dict(plan, action="stage", artifactSha256=hashlib.sha256(artifact).hexdigest(),
                            reason="replaces the VM's desktop service and keeps its permissions; answer what macOS still "
                                   "asks" + ("; the profile runs no tests until the VM qualifies again" if using else ""))
            return dict(plan, action="stage", artifactSha256=hashlib.sha256(artifact).hexdigest(),
                        bootstrapArtifacts=origin.get("bootstrapArtifacts"))
        if request.get("prepare"):
            provenance = {"template": source, "baselineId": identity}
            name = "qk-base-" + profile + "-" + tart.plan_id(
                {"source": provenance, "recipe": plan["recipeId"], "cost": cost})[:16]
            plan.update(candidate=name, sourceTemplate=provenance)
            owned = self.managed_origin(name, profile)
            if owned and owned.get("sourceTemplate") == provenance and owned["recipeId"] == plan["recipeId"]:
                self.inspect(installation, name)
                return dict(plan, action="attended")
            if self.vm(name).exists() or self.vm(name).is_symlink() or self.origin_path(name).exists():
                return dict(plan, action="pending", reason="managed candidate ownership is uncertain")
            return dict(plan, action="copy")
        if item and item["source"] == source and item["baselineId"] not in (None, identity):
            return dict(plan, action="pending", reason="baseline drift; approve a new template generation")
        if item and item["source"] == source and item["baselineId"] == identity and item.get("baseline", {}).get("recipeId") == plan["recipeId"] and item["verifiedAt"]:
            if (not fresh or (item["baseline"].get("provisioningId") == plan["provisioningId"]
                              and ("desktop" not in recipe or item["baseline"].get("desktopProtocol")
                                   == guest_desktop.protocol(recipe)))):
                return dict(plan, action="ready")
        if not fresh and recipe["runnerVersion"] in tart_runner.PACKAGED_RUNNER_VERSIONS:
            plan["qualificationLimit"] = tart_runner.QUALIFICATION_LIMIT
        return dict(plan, action="qualify")

    def fresh_evidence(self, name, profile, recipe, installation, identity, *, staged=True):
        self.clone_storage(name)
        origin = self.managed_origin(name, profile)
        if not origin:
            if self.renumbered(name, profile):
                raise ValueError("this Mac's disk was renumbered by a restart after the candidate was recorded; "
                                 "review --confirm-identity " + name + " --plan")
            raise ValueError("fresh-provisioning requires a locally restored managed candidate")
        info = self.origin_path(name).lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("fresh-provisioning evidence is not private")
        return tart_provisioning.verify(origin, self.registry.parent, recipe, installation, identity, staged=staged)

    def awaits_service(self, name, profile, recipe):
        """Whether the candidate's record is still bound to the desktop service that the recipe says it replaces."""
        if "previousService" not in recipe: return False
        history = (self.managed_origin(name, profile) or {}).get("freshProvisioning")
        return (isinstance(history, dict)
                and history.get("policyId") == tart_provisioning.policy(tart_desktop_service.earlier(recipe)))

    def origin_path(self, name):
        return self.registry.path.parent / "tart-baselines" / (name + ".json")

    def read_origin(self, name):
        """The private record of a managed candidate as written, which proves nothing about the VM there now."""
        try: origin = json.loads(self.origin_path(name).read_text())
        except (OSError, ValueError): return None
        if not isinstance(origin, dict): return None
        directory = origin.get("directory")
        if not isinstance(directory, list) or len(directory) != 2 or any(type(part) is not int for part in directory):
            return None
        return origin

    def renumbered(self, name, profile):
        """Whether a record without a volume differs from the VM there now by its device number alone."""
        origin, path = self.read_origin(name), self.vm(name)
        if (not origin or origin.get("profile") != profile or "volume" in origin or path.is_symlink()
                or not path.is_dir() or name in self.registry.read().get("baselineQuarantines", {})):
            return False
        now = path.stat()
        return origin["directory"][1] == now.st_ino and origin["directory"][0] != now.st_dev

    def identity_plan(self, request):
        """Give a record made before volumes were recorded its volume. The matching inode is not the proof: the
        VM's files must reproduce, under the recorded device number, the fingerprint kept when it was last prepared."""
        profile, name = request["profile"], request["template"]
        data = self.registry.read()
        item = self.registry.find(data, ("tart", profile))
        plan = {"parentId": self.registry.parent, "profile": profile, "operation": "confirm-identity",
                "template": name, "registrationRevision": item["revision"] if item else None}
        def pending(reason): return dict(plan, action="pending", reason=reason)
        if name in data.get("baselineQuarantines", {}):
            return pending("the interrupted candidate is quarantined and its identity cannot be confirmed")
        if data.get("baselineSetups"): return pending("an interrupted baseline setup needs operator recovery")
        if any(entry["leases"] or entry.get("doctorReplacement") for entry in data["registrations"]
               if entry["provider"] == "tart" and entry["source"] == name):
            return pending("the candidate has active reservations or a pending replacement")
        path, record = self.vm(name), self.origin_path(name)
        if not name.startswith("qk-base-") or path.is_symlink() or not path.is_dir():
            return pending("no managed candidate has this name")
        try: info = record.lstat()
        except OSError: return pending("the managed candidate has no provenance record")
        origin = self.read_origin(name)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                or not origin or origin.get("profile") != profile):
            return pending("managed candidate provenance is unreadable, not private or for another profile")
        if "volume" in origin:
            if self.managed_origin(name, profile): return dict(plan, action="ready", reason="the volume is already recorded")
            return pending("the candidate is not the one recorded on that volume")
        try:
            kept = (origin["freshProvisioning"]["events"][-1]["after"] if "freshProvisioning" in origin
                    else item["baselineId"] if item and item["source"] == name else None)
        except (KeyError, IndexError, TypeError):
            return pending("managed candidate provenance is incomplete")
        if not kept: return pending("no fingerprint of this candidate was kept; prepare a new one")
        volume = self.volume(path)
        if not volume: return pending("cannot establish the APFS volume identity")
        tool = self.tool.plan({"parentId": self.registry.parent, "profile": profile, "network": "none", "install": False})
        if tool["action"] != "use-existing": return pending(tool["reason"])
        self.info(tool["installation"], name)
        now = path.stat()
        if (origin["directory"][1] != now.st_ino
                or fingerprint(vm_files(path, deadline=time.monotonic() + 1800), origin["directory"][0]) != kept):
            return pending("the candidate differs from its record; prepare a new one")
        self.info(tool["installation"], name)
        return dict(plan, action="confirm", baselineId=kept, recordSha256=tart.digest(record), volume=volume,
                    recordedDevice=origin["directory"][0], currentDevice=now.st_dev,
                    reason="every file matches the record; only this Mac's name for the disk may have changed")

    def confirm_identity(self, request):
        plan = self.identity_plan(request)
        if not request["planId"]: return plan
        if tart.plan_id(plan) != request["planId"]: raise ValueError("baseline identity plan changed; review a fresh --plan")
        if plan["action"] != "confirm": return plan
        if reason := remote.here_unfit(exclusive=True): raise ValueError(reason)
        with self.admitted(plan["profile"]):
            if tart.plan_id(self.identity_plan(request)) != request["planId"]:
                raise ValueError("baseline identity plan changed before application")
            name = plan["template"]
            self.replace_origin(name, {**self.read_origin(name), "volume": plan["volume"], "device": plan["recordedDevice"]})
            if not self.managed_origin(name, plan["profile"]): raise ValueError("the recorded identity could not be confirmed")
        return dict(plan, action="ready", reason="the volume is recorded; a new device number no longer matters")

    def managed_origin(self, name, profile):
        if name in self.registry.read().get("baselineQuarantines", {}): return None
        path = self.vm(name)
        if (not name.startswith("qk-base-") or path.is_symlink() or not path.is_dir()
                or self.origin_path(name).is_symlink() or not self.origin_path(name).is_file()): return None
        origin = self.read_origin(name)
        identity = path.stat()
        if (origin and origin.get("profile") == profile
                and (isinstance(origin.get("image"), dict) or isinstance(origin.get("sourceTemplate"), dict))):
            if "volume" in origin:
                # The device number is only an observation once the volume itself is recorded.
                return origin if (origin["volume"] and origin["volume"] == self.volume(path)
                                  and origin["directory"][1] == identity.st_ino) else None
            if origin.get("directory") == [identity.st_dev, identity.st_ino]:
                return origin
            binding = self.registry.read().get("baselineRecoveryBindings", {}).get(name)
            if binding:
                current = self.restart_evidence(name, staging=False)
                if (binding.get("originDigest") == current["originDigest"]
                        and same_object(binding.get("candidate"), current["candidate"], unchanged=False)
                        and same_object(binding.get("origin"), current["origin"])):
                    return origin
        return None

    def record(self, plan, admission, name):
        self.journal.reserve(name, plan["profile"], plan["registrationRevision"], cost=plan["cost"],
                             slots=admission.maximum, model=admission.model, storage=self.storage,
                             network=plan["network"], image=plan.get("image"), recipe=plan["recipeId"],
                             existing=plan["action"] in ("stage", "bootstrap"), staging=plan["action"] == "bootstrap",
                             staged_from=plan["baselineId"] if plan["action"] == "stage" and plan.get("mode") == host.FRESH_MODE
                             else None, replacing="replacesService" in plan)

    def created(self, name):
        """Bind the incipient resource to its actual directory before verifying or booting it."""
        path = self.vm(name)
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            identity = os.fstat(fd)
            if identity.st_uid != os.getuid():
                raise ValueError("resource identity is uncertain")
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)
        self.journal.bind_resource(name, [identity.st_dev, identity.st_ino])

    def clear(self, name, plan=None, measured=None, *, pending=False, recovery=None):
        """Settle the setup's charge, once: publish its candidate or measured baseline, record its recovery, or
        only release it."""
        if recovery:
            self.journal.recover(name, recovery)
        elif pending:
            self.journal.publish_pending(name, plan["profile"], plan["registrationRevision"],
                                         capacity=plan["capacity"], contract=plan["expectedContract"])
        elif measured is not None:
            self.journal.publish_verified(name, plan["profile"], plan["registrationRevision"], source=plan["template"],
                                          identity=plan["baselineId"],
                                          ownership="managed" if plan.get("managed") else "imported",
                                          capacity=plan["capacity"], contract=plan["expectedContract"], measured=measured)
        else:
            self.journal.release(name)

    @contextlib.contextmanager
    def admitted(self, profile):
        """Hold the whole Mac for a setup. One that fails with its charge settled, or before it had one, has left no
        VM running, so it gives the Mac back at once. Raised inside the admission, its error would keep the Mac for
        inspection (vocaro/queuekeeper#649), as it still does while the journal charges this process."""
        failed = None
        with resources.Admission("Tart baseline " + profile, exclusive=True,
                                 slot_source=slot_sources.VM_SETUP) as admission, self.tool.locked():
            try: yield admission
            except Exception as error:
                if resources.ending(type(error)) != "uncertain" or self.charged(): raise
                failed = error
        if failed is not None: raise failed

    def charged(self):
        """Whether the journal still charges the Mac for a setup of this process."""
        here = host.environment_supervisor()
        return any(all(setup["owner"][key] == here[key] for key in ("pid", "boot", "start")) for setup in self.registry.read().get("baselineSetups", {}).values())

    def apply(self, request, plan_id):
        plan = self.plan(request)
        if tart.plan_id(plan) != plan_id: raise ValueError("baseline plan changed; review a fresh --plan")
        if plan["action"] in ("pending", "ready", "attended"): return plan
        if reason := remote.here_unfit(exclusive=True): raise ValueError(reason)
        with self.admitted(plan["profile"]) as admission:
            plan = self.plan(request)
            if tart.plan_id(plan) != plan_id: raise ValueError("baseline plan changed before application")
            recipe = recipe_at(self.registry.path.parent, plan["profile"])
            if plan["action"] == "create": return self.create(plan, admission)
            if plan["action"] == "copy": return self.copy_candidate(plan, admission)
            if plan["action"] == "stage": return self.stage_runner(plan, recipe, admission)
            if plan["action"] == "bootstrap": return self.bootstrap(plan, admission)
            return self.qualify(plan, recipe, admission)

    def restart_evidence(self, name, *, staging):
        found = {"candidate": path_evidence(self.vm(name), directory=True),
                 "origin": path_evidence(self.origin_path(name), directory=False),
                 "originDigest": tart.digest(self.origin_path(name))}
        if staging:
            found["staging"] = path_evidence(self.bootstrap_path(name), directory=True)
        return found

    def restart_record(self, item, plan):
        recorded = farm_restart.read_journal()
        if (recorded and recorded["state"] == "requested" and recorded.get("parent") == self.registry.parent
                and recorded.get("profile") == plan["profile"] and recorded.get("setup") == plan["journalId"]
                and recorded.get("boot") == item["owner"]["boot"] and recorded.get("logout") is False
                and recorded.get("uid") == os.getuid()
                and recorded.get("account") == pwd.getpwuid(os.getuid()).pw_name):
            return recorded
        return None

    def stopped_inventory(self, installation, name):
        inventory = json.loads(self.cli(installation, "list", "--source", "local", "--format", "json"))
        if not isinstance(inventory, list) or any(not isinstance(vm, dict) or vm.get("Source") != "local"
                or not label(vm.get("Name")) for vm in inventory):
            raise ValueError("cannot confirm the local VM inventory")
        names = [vm["Name"] for vm in inventory]
        if name not in names or len(set(names)) != len(names):
            raise ValueError("candidate has no unique local inventory entry")
        for other in names:
            self.info(installation, other)

    def quarantine_plan(self, data, name, item, plan, recorded):
        """Legacy proof can preserve both objects, but cannot certify volume continuity or qualify either."""
        if not recorded or recorded.get("setupIdentity") or self.storage != self.home / ".tart":
            raise ValueError("quarantine requires the matching legacy supervised restart and default local storage")
        if len(data.get("baselineSetups", {})) != 1 or not name.startswith("qk-base-") or not item.get("bootstrapDirectory"):
            raise ValueError("quarantine requires a managed candidate and its recorded offline staging")
        if any(reg["leases"] or reg.get("doctorReplacement") or
               (reg["provider"] == "tart" and reg["source"] == name and reg.get("verifiedAt"))
               for reg in data["registrations"]) or any(a["state"] != "released" for a in data.get("attempts", {}).values()):
            raise ValueError("quarantine cannot release an active or qualified environment")
        reading = host.admissions_now()
        maximum = (reading.get("limits") or {}).get("slotsMax")
        if (reading.get("state") != "observed" or reading.get("holders") != [] or reading.get("waiters") != []
                or reading.get("checkpoints") != [] or type(maximum) is not int
                or not isinstance(reading.get("unattributed"), list)
                or set(reading["unattributed"]) - set(item["slots"]) or set(item["slots"]) != set(range(maximum)) or host.environment_reservations(maximum) != (set(range(maximum)), True)):
            raise ValueError("the interrupted setup's exact charge or current admission state is uncertain")
        evidence = self.restart_evidence(name, staging=True)
        registry = path_evidence(self.registry.path, directory=False)
        old = item["identity"]
        stage = item["bootstrapDirectory"]
        origin = json.loads(self.origin_path(name).read_text())
        if (not isinstance(origin, dict) or origin.get("profile") != plan["profile"] or origin.get("directory") != old
                or not (isinstance(origin.get("image"), dict) or isinstance(origin.get("sourceTemplate"), dict))
                or evidence["candidate"]["inode"] != old[1] or evidence["staging"]["inode"] != stage[1]
                or old[0] != stage[0] or evidence["candidate"]["device"] == old[0]):
            raise ValueError("the legacy candidate, provenance and staging do not match the pre-boot proof")
        objects = [evidence[key] for key in ("candidate", "origin", "staging")] + [registry]
        volume = evidence["candidate"]["volume"]
        if (not volume["internal"] or volume["mount"] != "/System/Volumes/Data"
                or any(obj["volume"] != volume or obj["device"] != evidence["candidate"]["device"] for obj in objects)):
            raise ValueError("the legacy preserved objects are not on the same current internal Data volume")
        requested_at = recorded.get("requestedAt")
        if not isinstance(requested_at, (int, float)) or not 0 < requested_at <= time.time() or not all(
                0 < obj["birth"] <= requested_at and obj["mtime"] <= requested_at * 1e9
                and obj["ctime"] <= requested_at * 1e9 for obj in objects):
            raise ValueError("the legacy objects changed since the guarded restart request")
        tool = self.tool.plan({"parentId": self.registry.parent, "profile": plan["profile"],
                               "network": item["network"], "install": False})
        if tool["action"] != "use-existing": raise ValueError(tool["reason"])
        self.stopped_inventory(tool["installation"], name)
        return dict(plan, action="recover", disposition="quarantine-candidate", preserved=evidence,
                    registryEvidence=registry, reason="legacy boot has no stable pre-boot volume UUID; preserve both objects unqualified")

    def users(self, name):
        """The processes that name the VM, or have it or its staging folder open: {PID: (start, owner, program)}, without
        this command and what started it. ValueError when that cannot be read whole."""
        try:
            named = subprocess.run(["pgrep", "-f", re.escape(name)], capture_output=True, text=True, timeout=60)
            if named.returncode not in (0, 1) or named.stderr: raise ValueError("the running processes cannot be read")
            pids = set(named.stdout.split())
            for path in (self.vm(name), self.bootstrap_path(name)):
                if path.is_symlink(): raise ValueError(f"{path} became a symlink")
                if not path.exists(): continue
                # Our own open folder has to be listed too, or the listing says nothing.
                descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try: opened = subprocess.run(["lsof", "-nP", "-t", "+w", "+D", str(path)], capture_output=True, text=True, timeout=60)
                finally: os.close(descriptor)
                listed = set(opened.stdout.split())
                if opened.returncode not in (0, 1) or opened.stderr or str(os.getpid()) not in listed:
                    raise ValueError(f"what has {path} open cannot be read")
                pids |= listed
            found = {}
            for pid in sorted(map(int, pids - {str(os.getpid())})):
                try: start = host.kernel_start(pid, precise=True)
                except LookupError: continue
                shown = subprocess.run(["ps", "-p", str(pid), "-o", "uid=,comm="], capture_output=True, text=True, timeout=30)
                if shown.returncode: continue
                owner, program = shown.stdout.strip().split(None, 1)
                found[pid] = start, int(owner), program
            return found
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError("the running processes cannot be read") from error

    def setup_program(self, program):
        """Whether a program is one that a killed setup can leave running for its VM: the macOS service that runs the
        guest, which is no child of the setup, Tart itself, or the first boot's window."""
        if program.startswith(GUEST_SERVICES) or FIRST_BOOT_PROGRAM.search(program): return True
        installation = self.tool.plan({"parentId": self.registry.parent, "profile": None, "network": None,
                                       "install": False}).get("installation")
        return bool(installation) and os.path.realpath(program) == os.path.realpath(installation["executable"])

    def leftovers(self, name, item):
        """What an interrupted setup left running on this boot, for a recovery to stop, and why it cannot recover, or
        None. What the plan lists is all that would be stopped, so anything else that uses the VM has to go first."""
        pid = item["owner"]["pid"]
        alive = host.supervisor_alive(item["owner"])
        if alive: return [], f"its process, PID {pid}, still runs; let it finish or stop it, then plan again"
        if alive is None: return [], f"whether its process, PID {pid}, still runs cannot be read; plan again"
        try: users = self.users(name)
        except ValueError as error: return [], f"{error}; plan again"
        stop = []
        for pid, (start, owner, program) in users.items():
            if owner != os.getuid() or not self.setup_program(program):
                return [], f"PID {pid} ({program}) uses its VM and is not part of the setup; quit it, then plan again"
            stop.append({"pid": pid, "start": start, "program": program})
        return stop, None

    def stop_leftovers(self, stop):
        """End exactly the reviewed processes. Each is signaled only while its PID is still that process."""
        def left():
            found = []
            for entry in stop:
                try:
                    if host.kernel_start(entry["pid"], precise=True) == entry["start"]: found.append(entry["pid"])
                except LookupError: pass
            return found
        for number in (signal.SIGTERM, signal.SIGKILL):
            for pid in left():
                with contextlib.suppress(ProcessLookupError): os.kill(pid, number)
            deadline = time.monotonic() + LEFTOVER_WAIT
            while left() and time.monotonic() < deadline: time.sleep(0.1)
        if pids := left():
            raise ValueError("the interrupted setup's PID " + ", ".join(map(str, pids)) + " could not be stopped, so the Mac "
                             "stays reserved; restart that Mac, then plan again")

    def recovery_plan(self, request, *, before_restart=False):
        """A lost supervisor's child may still be working. A new boot fences old processes; on the same boot,
        only stopping what is left of them does (leftovers)."""
        profile = request["profile"]
        plan = {"parentId": self.registry.parent, "profile": profile, "operation": "recover"}
        data = self.registry.read()
        matching = [(name, item) for name, item in data.get("baselineSetups", {}).items() if item["profile"] == profile]
        if not matching: return dict(plan, action="ready", reason="no unresolved baseline setup")
        name, item = matching[0]
        plan.update(resource=name, journalId=self.journal.journal_id(item))
        if item["storage"] != str(self.storage) or item["identity"] is None:
            return dict(plan, action="pending", reason="the setup's concrete resource identity is uncertain")
        boot = host.output(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], timeout=5)
        if before_restart:
            if not boot or boot != item["owner"]["boot"] or host.supervisor_alive(item["owner"]) is not False:
                return dict(plan, action="pending", reason="the setup's original supervisor is not proved gone on this boot")
        elif not boot or boot == item["owner"]["boot"]:
            stop, why = self.leftovers(name, item) if boot else ([], "this Mac's boot cannot be read; plan again")
            if why: return dict(plan, action="pending", reason="the interrupted setup is not proved to have ended: " + why)
            if stop: plan["stop"] = stop
        plan["boot"] = boot
        recorded = None if before_restart else self.restart_record(item, plan)
        if request.get("quarantine"):
            if before_restart: raise ValueError("quarantine is a post-boot recovery")
            return self.quarantine_plan(data, name, item, plan, recorded)
        stable = recorded.get("setupIdentity") if recorded else None
        staging = "bootstrapDirectory" in item and (self.bootstrap_path(name).exists() or self.bootstrap_path(name).is_symlink())
        if stable:
            evidence = self.restart_evidence(name, staging=staging)
            if (stable.get("originDigest") != evidence["originDigest"] or not all(
                    same_object(stable.get(key), evidence[key]) for key in ("candidate", "origin"))
                    or (staging and not same_object(stable.get("staging"), evidence["staging"]))):
                raise ValueError("the stable APFS recovery proof no longer matches the candidate or staging")
            plan["binding"] = {key: evidence[key] for key in ("candidate", "origin", "originDigest")}
        if "bootstrapDirectory" in item:
            staged = self.bootstrap_path(name)
            if staged.exists() or staged.is_symlink():
                if not stable and not self.bootstrap_owned(name, item["bootstrapDirectory"]):
                    return dict(plan, action="pending", reason="offline staging directory identity is uncertain; review --quarantine-interrupted for a matching legacy restart")
                plan["bootstrapDirectory"] = ([evidence["staging"]["device"], evidence["staging"]["inode"]]
                                              if stable else item["bootstrapDirectory"])
        path = self.vm(name)
        if path.is_symlink(): return dict(plan, action="pending", reason="the setup resource became a symlink")
        if not path.exists():
            if before_restart: return dict(plan, action="pending", reason="the candidate is missing")
            for other in self.vms.iterdir():
                if other.is_symlink(): continue
                identity = other.stat()
                if [identity.st_dev, identity.st_ino] == item["identity"]:
                    return dict(plan, action="pending", reason="the baseline setup resource was renamed")
            return dict(plan, action="recover", disposition="absent")
        identity = path.stat()
        if not stable and [identity.st_dev, identity.st_ino] != item["identity"]:
            return dict(plan, action="pending", reason="the setup's concrete resource identity changed")
        tool = self.tool.plan({"parentId": self.registry.parent, "profile": profile,
                               "network": item["network"], "install": False})
        if tool["action"] != "use-existing":
            return dict(plan, action="pending", reason=tool["reason"])
        installation = tool["installation"]
        # A VM that is still to be stopped is read again once it was.
        if "stop" not in plan: self.info(installation, name)
        disposition = "delete-probe" if name.startswith("qk-probe-") else "keep-candidate"
        if disposition == "keep-candidate" and not stable and not self.managed_origin(name, profile):
            return dict(plan, action="pending", reason="the stopped candidate lacks confirmed setup provenance")
        if before_restart:
            if disposition != "keep-candidate":
                return dict(plan, action="pending", reason="only a proven stopped managed candidate permits recovery restart")
            self.stopped_inventory(installation, name)
            return dict(plan, action="restart", disposition=disposition,
                        restartIdentity=self.restart_evidence(name, staging=staging))
        if disposition == "keep-candidate" and self.interrupted_stage(name, item):
            plan.update(interruptedStage=item["stagedFrom"], reason="the interrupted runner stage is recorded, approving "
                        "nothing; Queuekeeper cannot tell whether the VM was also changed since. Review a new --prepare-runner plan")
        return dict(plan, action="recover", disposition=disposition, installation=installation)

    def interrupted_stage(self, name, item):
        """The record of a candidate whose runner stage was interrupted, when its history ends where that stage began.
        A first boot is not one: it may have left a half-installed guest."""
        origin = self.read_origin(name)
        try: started = origin["freshProvisioning"]["events"][-1]["after"] if "volume" in origin else None
        except (KeyError, IndexError, TypeError): return None
        return origin if started and started == item.get("stagedFrom") else None

    def recover(self, request):
        plan = self.recovery_plan(request)
        if not request["planId"]: return plan
        if tart.plan_id(plan) != request["planId"]: raise ValueError("baseline recovery plan changed")
        if plan["action"] != "recover": return plan
        # The unresolved setup already reserves the host's slots. Do not ask a second
        # admission to acquire those slots before releasing the original charge.
        with self.tool.locked():
            plan = self.recovery_plan(request)
            if tart.plan_id(plan) != request["planId"]: raise ValueError("baseline recovery plan changed")
            name = plan["resource"]
            if stop := plan.get("stop"):
                self.stop_leftovers(stop)
                reviewed = {key: value for key, value in plan.items() if key != "stop"}
                plan = self.recovery_plan(request)
                if plan != reviewed: raise ValueError("the interrupted setup's VM changed while it was stopped; plan again")
            if plan["disposition"] == "delete-probe":
                self.cli(plan["installation"], "delete", name)
                if self.vm(name).exists() or self.vm(name).is_symlink():
                    raise ValueError("probe removal could not be confirmed")
            if "bootstrapDirectory" in plan:
                self.remove_bootstrap(name, plan["bootstrapDirectory"])
            updated = None
            if "interruptedStage" in plan:
                origin = self.read_origin(name)
                identity = self.inspect(plan["installation"], name)
                # An unchanged disk was never booted, and its history is still whole.
                if identity != plan["interruptedStage"]:
                    updated = tart_provisioning.advance(origin, "stage-interrupted", plan["interruptedStage"], identity)
            # The settled journal comes first: a restart proof binds the record as it was, so a second attempt could
            # not follow a record that had already changed.
            self.clear(name, recovery=plan)
            if updated:
                if self.managed_origin(name, plan["profile"]) != origin:
                    raise ValueError("managed candidate ownership changed; its interrupted stage was not recorded")
                self.write_origin(name, updated)
        settled = self.recovery_plan(request)
        if plan["disposition"] == "keep-candidate" and settled["action"] == "ready":
            settled["reason"] = f"the Mac is released and {name} is kept; to delete it, review --delete-candidate {name} --plan"
        return settled

    def deletion_plan(self, request):
        """Delete one managed candidate that nothing needs: its VM, private record, passwords and staging folder."""
        name, profile = request["template"], request["profile"]
        plan = {"parentId": self.registry.parent, "profile": profile, "operation": "delete-candidate", "resource": name}
        def pending(reason): return dict(plan, action="pending", reason=reason)
        if not name.startswith("qk-base-"): return pending("only a VM that Queuekeeper made, named qk-base-, can be deleted")
        data = self.registry.read()
        if data.get("baselineSetups"): return pending("a baseline setup is unresolved; review --recover-setup --plan first")
        quarantine = data.get("baselineQuarantines", {}).get(name)
        if quarantine:
            if quarantine["profile"] != profile: return pending(f"the candidate is quarantined for profile {quarantine['profile']}")
            restart = farm_restart.read_journal()
            if restart and restart.get("setup") == quarantine["journalId"] and restart["state"] == "requested":
                return pending("the restart that led to its quarantine is not verified yet; finish it with qk farm restart")
        if any(item["provider"] == "tart" and item["source"] == name
               and (item.get("verifiedAt") or item.get("baselineId") or item["leases"] or item.get("doctorReplacement"))
               for item in data["registrations"]):
            return pending("a profile runs tests from this VM; remove its registration first")
        if any(attempt["state"] != "released" for attempt in data.get("attempts", {}).values()):
            return pending("a test in a VM is unfinished; plan again once it has ended")
        path, record = self.vm(name), self.origin_path(name)
        # Without its VM, the record is what an interrupted deletion left.
        if path.exists() or path.is_symlink():
            if quarantine:
                if not self.still_preserved(name, quarantine): return pending("the VM or its record is not the one that was quarantined")
            elif not self.managed_origin(name, profile): return pending("no private record proves that Queuekeeper made this VM for this profile")
        elif record.is_symlink() or (self.read_origin(name) or {}).get("profile") != profile:
            return dict(plan, action="ready", reason="no such candidate of this profile is here")
        try: users = self.users(name)
        except ValueError as error: return pending(f"{error}; plan again")
        for pid, (_, _, program) in users.items(): return pending(f"PID {pid} ({program}) uses it; quit it, then plan again")
        tool = self.tool.plan({"parentId": self.registry.parent, "profile": profile, "network": None, "install": False})
        if tool["action"] != "use-existing": return pending(tool["reason"])
        if path.exists():
            self.info(tool["installation"], name)
            plan["generation"] = [[entry.name, entry.stat().st_ino, entry.stat().st_size, entry.stat().st_mtime_ns]
                                  for entry in sorted(path.iterdir())]
            plan["allocatedGiB"] = round(sum(entry.stat().st_blocks for entry in path.iterdir()) * 512 / (1 << 30), 1)
        staging = self.bootstrap_path(name)
        if staging.exists() or staging.is_symlink():
            info = staging.lstat()
            if not self.bootstrap_owned(name, [info.st_dev, info.st_ino]):
                return pending("the candidate's staging folder is not this account's private folder")
            if quarantine and quarantine["preserved"]["staging"]["inode"] != info.st_ino:
                return pending("the staging folder is not the one that was quarantined")
            plan["staging"] = [info.st_dev, info.st_ino]
        directory = self.registry.path.parent
        plan["files"] = [str(file) for file in (tart_bootstrap.desktop_password_path(directory, name),
                                               tart_bootstrap.desktop_password_path(directory, name, admin=True), record)
                         if file.exists() or file.is_symlink()]
        try: named = recipe_at(directory, profile).get("template") == name
        except (OSError, ValueError): named = False
        if quarantine: plan["quarantine"] = quarantine["journalId"]
        return dict(plan, action="delete", installation=tool["installation"],
                    reason=("this VM was kept as evidence of an interrupted setup, and " if quarantine else "") + "this cannot be undone"
                    + ("; the profile's private recipe names this VM, so set its template to null before you restore another" if named else ""))

    def still_preserved(self, name, quarantine):
        """Whether a quarantined VM and its record are the objects that were set aside, by volume and inode."""
        try: current = self.restart_evidence(name, staging=False)
        except (OSError, ValueError): return False
        kept = quarantine["preserved"]
        return (kept.get("originDigest") == current["originDigest"]
                and all(same_object(kept.get(key), current[key], unchanged=False) for key in ("candidate", "origin")))

    def delete_candidate(self, request):
        plan = self.deletion_plan(request)
        if not request["planId"]: return plan
        if tart.plan_id(plan) != request["planId"]: raise ValueError("the deletion plan changed; review a fresh --plan")
        if plan["action"] != "delete": return plan
        with self.tool.locked():
            plan = self.deletion_plan(request)
            if tart.plan_id(plan) != request["planId"]: raise ValueError("the deletion plan changed; review a fresh --plan")
            name = plan["resource"]
            if "generation" in plan:
                self.cli(plan["installation"], "delete", name)
                if self.vm(name).exists() or self.vm(name).is_symlink(): raise ValueError("the VM's deletion could not be confirmed")
            if "staging" in plan: self.remove_bootstrap(name, plan["staging"])
            if "quarantine" in plan: self.journal.end_quarantine(name, plan["quarantine"])
            # The record goes last: with it, an interrupted deletion can be planned again.
            for file in plan["files"]: Path(file).unlink(missing_ok=True)
        return self.deletion_plan(request)

    def create(self, plan, admission):
        name = plan["candidate"]
        record = self.origin_path(name)
        if self.vm(name).exists() or record.exists(): raise ValueError("managed baseline ownership is uncertain")
        image = plan["image"]
        with tempfile.TemporaryDirectory(prefix="ipsw-", dir=self.tool.root) as work:
            image_source = image.get("url")
            if "path" in image:
                staged = Path(work) / "approved.ipsw"
                shutil.copyfile(image["path"], staged)
                if tart.digest(staged) != image["sha256"]: raise ValueError("approved IPSW changed during staging")
                image_source = str(staged)
            self.record(plan, admission, name)
            self.cli(plan["installation"], "create", name, "--from-ipsw", image_source,
                     "--disk-size", str(plan["cost"]["diskGiB"]), timeout=3600)
            self.created(name)
        self.info(plan["installation"], name)
        identity = self.vm(name).stat()
        origin = {"profile": plan["profile"], "image": image, "recipeId": plan["recipeId"],
                  "directory": [identity.st_dev, identity.st_ino]}
        if volume := self.volume(self.vm(name)): origin["volume"] = volume
        if plan.get("mode") == host.FRESH_MODE:
            origin["freshProvisioning"] = tart_provisioning.restored(plan, self.inspect(plan["installation"], name))
        with os.fdopen(os.open(record, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
            json.dump(origin, stream)
            stream.flush()
            os.fsync(stream.fileno())
        self.clear(name, plan, pending=True)
        return dict(plan, action="attended", template=name)

    def copy_candidate(self, plan, admission):
        """Create a stopped, independently writable candidate before attended preparation."""
        name, source = plan["candidate"], plan["template"]
        installation = plan["installation"]
        path, original = self.vm(name), self.vm(source)
        record = self.origin_path(name)
        if path.exists() or path.is_symlink() or record.exists():
            raise ValueError("managed candidate ownership is uncertain")
        if self.inspect(installation, source) != plan["baselineId"]:
            raise ValueError("source changed before candidate copy")
        self.record(plan, admission, name)
        self.cli(installation, "clone", source, name, timeout=900)
        self.created(name)
        self.inspect(installation, name)
        if any(os.path.samefile(original / file, path / file) for file in FILES):
            raise ValueError("candidate does not have separate writable state")
        if self.inspect(installation, source) != plan["baselineId"]:
            raise ValueError("source changed during candidate copy")
        identity = path.stat()
        origin = {"profile": plan["profile"], "sourceTemplate": plan["sourceTemplate"],
                  "recipeId": plan["recipeId"], "directory": [identity.st_dev, identity.st_ino]}
        if volume := self.volume(path): origin["volume"] = volume
        with os.fdopen(os.open(record, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
            json.dump(origin, stream)
            stream.flush()
            os.fsync(stream.fileno())
        self.clear(name, plan, pending=True)
        return dict(plan, action="attended")

    def write_origin(self, name, origin):
        # The record there now, or a restart binding, proves this is the same managed object. Record its volume,
        # and keep the device number that its earlier fingerprints were made with.
        found = self.managed_origin(name, origin["profile"])
        if found and "volume" not in origin and origin["directory"] == found["directory"]:
            if volume := self.volume(self.vm(name)):
                origin = {**origin, "volume": volume, "device": origin["directory"][0]}
        self.replace_origin(name, origin)

    def replace_origin(self, name, origin):
        destination = self.origin_path(name)
        with tempfile.NamedTemporaryFile(mode="w", dir=destination.parent, prefix=".origin-", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump(origin, stream)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(temporary, destination)
            finally:
                temporary.unlink(missing_ok=True)

    def bootstrap_path(self, name):
        return self.tool.root / ("bootstrap-" + name)

    def bootstrap_owned(self, name, expected):
        path = self.bootstrap_path(name)
        try:
            info = path.lstat()
        except OSError:
            return False
        return (stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
                and expected == [info.st_dev, info.st_ino])

    def remove_bootstrap(self, name, expected):
        if not self.bootstrap_owned(name, expected):
            raise ValueError("offline staging ownership is uncertain; reservation retained")
        shutil.rmtree(self.bootstrap_path(name))

    def operator_console(self):
        return os.stat("/dev/console").st_uid == os.getuid()

    def bootstrap(self, plan, admission):
        """Attended, disconnected setup of an owned candidate, before guest RPC exists."""
        name, installation = plan["template"], plan["installation"]
        if not self.operator_console():
            raise ValueError("apply attended bootstrap from the receiving Mac's operator console")
        artifacts = tart_bootstrap.approved(self.registry.path.parent, plan["profile"])
        native = "firstBoot" in plan
        desktop = plan.get("desktopFirstBoot", False)
        if tart_bootstrap.public(artifacts, cli=native, desktop=desktop, generation=plan["baselineId"]) != plan["artifacts"]:
            raise ValueError("bootstrap artifact approval changed")
        origin = self.managed_origin(name, plan["profile"])
        if not origin or self.inspect(installation, name) != plan["baselineId"]:
            raise ValueError("managed candidate changed before attended bootstrap")
        self.record(plan, admission, name)
        self.created(name)
        if self.managed_origin(name, plan["profile"]) != origin or self.inspect(installation, name) != plan["baselineId"]:
            raise ValueError("managed candidate changed during setup; reservation retained")
        path = self.bootstrap_path(name)
        if ":" in str(path):
            raise ValueError("unsupported offline staging path; reservation retained")
        path.mkdir(mode=0o700)
        info = path.lstat()
        identity = [info.st_dev, info.st_ino]
        self.journal.bind_staging(name, identity)
        uncertain = False
        try:
            if native:
                origin = dict(origin, setupCredentialPolicy=tart_bootstrap.AUTO_LOGIN_POLICY)
                self.write_origin(name, origin)
                origin = self.managed_origin(name, plan["profile"])
                if not origin or origin.get("setupCredentialPolicy") != tart_bootstrap.AUTO_LOGIN_POLICY:
                    raise ValueError("native credential policy could not be recorded")
            tart_bootstrap.stage(artifacts, path, cli=native, desktop=desktop, generation=plan["baselineId"])
            if desktop:
                password = tart_bootstrap.desktop_password(self.registry.path.parent, name, create=True)
                tart_bootstrap.write_private(path / tart_bootstrap.DESKTOP_PASSWORD, password + "\n")
                password = tart_bootstrap.desktop_password(self.registry.path.parent, name, create=True, admin=True)
                tart_bootstrap.write_private(path / tart_bootstrap.ADMIN_PASSWORD, password + "\n")
            if native:
                names = {tart_bootstrap.CLI_INSTALLER, tart_bootstrap.CLI_LAUNCHER,
                         tart_bootstrap.ROTATION_SOURCE, tart_bootstrap.ROTATION_GENERATION,
                         tart_bootstrap.AUTO_LOGIN_MARKER}
                names.update(tart_bootstrap.COPY_FILES & set(plan["artifacts"]))
                if desktop:
                    names.add(tart_bootstrap.DESKTOP_FIRST_BOOT)
                for filename in names:
                    staged = path / filename
                    reviewed = plan["artifacts"][filename]
                    if (staged.is_symlink() or not staged.is_file() or staged.stat().st_size != reviewed["size"]
                            or tart.digest(staged) != reviewed["sha256"]):
                        raise ValueError("reviewed CLI installer or launcher changed during staging")
                for executable in (tart_bootstrap.CLI_LAUNCHER, tart_bootstrap.COPY_LAUNCHER, tart_bootstrap.COPY_BINARY):
                    if executable in names and (path / executable).stat().st_mode & 0o777 != 0o755:
                        raise ValueError("reviewed CLI launcher is not executable" if executable == tart_bootstrap.CLI_LAUNCHER
                                         else "reviewed copy companion or launcher is not executable")
            if not self.bootstrap_owned(name, identity):
                raise ValueError("offline staging directory changed")
            if native:
                self.native_first_boot(plan, name, path)
            else:
                self.attended_guest(plan, name, path)
            self.info(installation, name)
            if self.managed_origin(name, plan["profile"]) != origin:
                raise ValueError("managed candidate ownership changed")
            updated = dict(origin, bootstrapArtifacts=plan["artifacts"])
            if plan.get("mode") == host.FRESH_MODE:
                evidence = {"materials": plan["artifacts"]}
                if native: evidence["firstBoot"] = plan["firstBoot"]
                updated = tart_provisioning.advance(updated, "attended", plan["baselineId"],
                                                    self.inspect(installation, name), **evidence)
            self.write_origin(name, updated)
            origin = self.managed_origin(name, plan["profile"])
            if not origin: raise ValueError("managed candidate ownership changed")
            result = dict(plan, action="attended", reason="candidate stopped; review a fresh --prepare-runner plan")
        except GuestStopUncertain:
            uncertain = True
            raise
        finally:
            if not uncertain:
                if not origin or self.managed_origin(name, plan["profile"]) != origin:
                    raise ValueError("managed candidate ownership changed; reservation retained")
                self.info(installation, name)
                self.remove_bootstrap(name, identity)
                self.clear(name)
        return result

    def native_first_boot(self, plan, name, directory):
        with tart_first_boot.built(plan["firstBoot"]) as executable:
            if self.inspect(plan["installation"], name) != plan["baselineId"]:
                raise ValueError("stopped candidate changed before native first boot")
            try:
                status = tart_first_boot.run(executable, self.vm(name), directory)
            except processes.Unconfirmed as error:
                raise GuestStopUncertain(f"{error}; reservation retained") from error
            except (OSError, processes.Interrupted) as error:
                raise GuestStopUncertain("native first boot was interrupted; reservation retained") from error
            if status == 2:
                raise ValueError("native first boot cancelled or refused; restore a new candidate if its state changed")
            if status:
                raise GuestStopUncertain("native first boot did not confirm guest shutdown; reservation retained")

    def attended_guest(self, plan, name, directory):
        # The wrapper owns both disconnected socket ends while Tart runs. Let
        # admission's process supervisor record the wrapper and its descendants,
        # so an interrupted console command can be recovered with process proof.
        wrapper = """import socket, subprocess, sys
left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
with left, right:
    result = subprocess.run([*sys.argv[1:], '--net-fd', str(left.fileno())],
                            stdin=subprocess.DEVNULL, pass_fds=(left.fileno(),))
    raise SystemExit(result.returncode)
"""
        print("Attended setup: " + ATTENDED_WARNING + ".", file=sys.stderr, flush=True)
        installation = plan["installation"]
        command = [sys.executable, "-I", "-c", wrapper, installation["executable"], "run", name,
                   "--no-audio", "--no-usb-accessories", "--no-clipboard", "--dir=bootstrap:" + str(directory) + ":ro"]
        with tempfile.TemporaryDirectory(prefix="qk-attended-boot-") as temporary:
            try:
                status = processes.run(command, cwd="/", log_path=Path(temporary) / "boot.log", timeout=ATTENDED_LIMIT,
                                       kill_after=60, env={**os.environ, "TART_HOME": str(self.storage)})
            except processes.Unconfirmed as error:
                raise GuestStopUncertain("attended guest may still be running; reservation retained") from error
            except processes.TimedOut as error:
                raise ValueError(f"attended setup reached its limit of {ATTENDED_LIMIT // 60} minutes while it waited for "
                                 "a person to finish in the guest and shut it down; the VM is stopped") from error
            except processes.Interrupted as error:
                raise ValueError("attended setup ended without successful shutdown") from error
            if status:
                raise ValueError("attended VM boot did not complete")

    def runner_artifact(self, recipe):
        path = self.registry.path.parent / "tart-baselines" / recipe["runnerVersion"]
        data = tart_runner.artifact_bytes(path)
        if hashlib.sha256(data).hexdigest() != recipe["runnerSha256"]:
            raise ValueError("guest runner artifact digest differs from the approved recipe")
        return data

    def check_strict_import_admin(self, guest):
        # A strict import has no trustworthy native setup provenance. Reserve
        # the native administrator name for its managed fresh-provisioning path.
        # Even a copy renamed outside the managed inventory cannot qualify
        # through strict import while that account is present.
        check = """import pwd
try:
    pwd.getpwnam("qk-admin")
except KeyError:
    print("absent")
else:
    print("present")
"""
        if guest(*tart_runner.GUEST_PYTHON, "-c", check) != "absent":
            raise ValueError("strict imports cannot use the reserved native qk-admin account; use its reviewed fresh-provisioning profile")

    def check_admin_rotation(self, guest, materials):
        """A standard guest can read, but cannot create or replace, this root proof."""
        receipt = tart_bootstrap.ROTATION_RECEIPT
        directory = str(Path(receipt).parent)
        try:
            for path in (directory, receipt):
                guest("/bin/test", "!", "-L", path)
            guest("/bin/test", "-d", directory)
            guest("/bin/test", "-f", receipt)
            if (guest("/usr/bin/stat", "-f", "%u:%g:%Lp", directory) != "0:0:755"
                    or guest("/usr/bin/stat", "-f", "%u:%g:%Lp:%l", receipt) != "0:0:444:1"):
                raise ValueError()
            admin = guest("/usr/bin/dscl", ".", "-read", "/Users/qk-admin", "GeneratedUID").split()
            uid = guest("/usr/bin/id", "-u", "qk-admin")
            groups = guest("/usr/bin/id", "-Gn", "qk-admin").split()
            if (len(admin) != 2 or admin[0] != "GeneratedUID:" or not uid.isdecimal() or int(uid) < 501
                    or "admin" not in groups):
                raise ValueError()
            uuid.UUID(admin[1])
            proof = guest("/bin/cat", receipt).splitlines()
            expected = ["qk-admin-rotation-verified-v1", materials[tart_bootstrap.CLI_INSTALLER]["sha256"], admin[1]]
            automatic = tart_bootstrap.AUTO_LOGIN_MARKER in materials
            if len(proof) != (5 if automatic else 4) or proof[:3] != expected:
                raise ValueError()
            binding = tart_bootstrap.rotation_generation(proof[3])
            if materials[tart_bootstrap.ROTATION_GENERATION] != {
                    "sha256": hashlib.sha256(binding).hexdigest(), "size": len(binding)}:
                raise ValueError()
            if automatic:
                if proof[4] != tart_bootstrap.AUTO_LOGIN_MARKER:
                    raise ValueError()
                # sysadminctl emits its status on stderr. Read only its exact
                # affirmative OFF result; an unavailable or ambiguous query refuses.
                # A desktop guest may instead sign in its own test account.
                status = guest("/bin/sh", "-c", "LC_ALL=C /usr/sbin/sysadminctl -autologin status 2>&1")
                allowed = [tart_bootstrap.AUTO_LOGIN_STATUS]
                if tart_bootstrap.DESKTOP_FIRST_BOOT in materials: allowed.append(tart_bootstrap.DESKTOP_LOGIN_STATUS)
                if not any(re.fullmatch(pattern, status) for pattern in allowed):
                    raise ValueError()
        except (KeyError, ValueError, TypeError, IndexError):
            raise GuestPrerequisiteUnavailable("the reviewed guest administrator automatic-login disablement or password rotation is missing or unverified; restore a new approved candidate") from None

    def check_bootstrap(self, guest, plan, recipe):
        try:
            uid = guest("/usr/bin/id", "-u")
            groups = guest("/usr/bin/id", "-Gn").split()
            name = guest("/usr/bin/id", "-un")
        except ValueError:
            raise GuestPrerequisiteUnavailable("configure the guest agent to run as the standard qk-test login") from None
        if not uid.isdecimal() or int(uid) < 501 or not groups or {"wheel", "admin"} & set(groups) or name != "qk-test":
            raise GuestPrerequisiteUnavailable("configure the guest agent to run as the standard qk-test login")
        if materials := plan.get("bootstrapArtifacts"):
            for filename, path in ((tart_bootstrap.FILES["agent"], tart_bootstrap.AGENT_PATH),
                                   (tart_bootstrap.DAEMON_NAME, "/Library/LaunchDaemons/" + tart_bootstrap.DAEMON_NAME)):
                try:
                    digest = guest("/usr/bin/shasum", "-a", "256", path).split()[0]
                except (IndexError, ValueError):
                    raise GuestPrerequisiteUnavailable("install the reviewed RPC-only agent and launch daemon in the candidate") from None
                if digest != materials.get(filename, {}).get("sha256"):
                    raise GuestPrerequisiteUnavailable("installed guest agent or daemon differs from the reviewed offline artifacts")
        if materials and tart_bootstrap.ROTATION_SOURCE in materials:
            self.check_admin_rotation(guest, materials)
        python = list(tart_runner.GUEST_PYTHON)
        try:
            current = guest(*python, "-c", "import sys; print(sys.version_info >= (3, 14))")
        except ValueError:
            current = None
        if current != "True":
            raise GuestPrerequisiteUnavailable("install Python 3.14 or newer in the guest, then shut down and review a new plan")
        try:
            os_build = guest("/usr/bin/sw_vers", "-buildVersion")
            os_version = guest("/usr/bin/sw_vers", "-productVersion")
        except ValueError:
            raise GuestPrerequisiteUnavailable("confirm the approved macOS build inside the candidate") from None
        if os_build != recipe["osBuild"] or os_version.removesuffix(".0") != recipe["contract"]["os"][6:].removesuffix(".0"):
            raise GuestPrerequisiteUnavailable("candidate macOS build differs from the approved recipe")
        xcode = recipe["xcodePath"] + "/Contents/Developer/usr/bin/xcodebuild"
        try:
            lines = guest(xcode, "-version").splitlines()
            guest(xcode, "-checkFirstLaunchStatus")
        except ValueError:
            raise GuestPrerequisiteUnavailable("install the approved Xcode and complete its first launch and licensing in the candidate") from None
        if ("Build version " + recipe["xcodeBuild"] not in lines or
                "Xcode " + recipe["contract"]["toolchain"].removeprefix("xcode-") not in lines):
            raise GuestPrerequisiteUnavailable("installed Xcode build differs from the approved recipe")
        return python

    def stage_runner(self, plan, recipe, admission):
        if plan.get("attendedDesktopStage") and not self.operator_console():
            raise ValueError("apply attended desktop runner staging from the receiving Mac's operator console")
        name = plan["template"]
        installation = plan["installation"]
        data = self.runner_artifact(recipe)
        picker = tart_picker.payload(recipe["pickerArtifact"]) if "pickerArtifact" in recipe else None
        origin = self.managed_origin(name, plan["profile"])
        if not origin or self.inspect(installation, name) != plan["baselineId"]:
            raise ValueError("managed candidate changed before runner staging")
        self.record(plan, admission, name)
        self.created(name)
        if self.managed_origin(name, plan["profile"]) != origin or self.inspect(installation, name) != plan["baselineId"]:
            raise ValueError("managed candidate changed during staging; reservation retained")
        uncertain = False
        service_replaced = False
        diagnostics = None
        refusal_details = None
        keychain_failure = None
        desktop_status = None
        result = None
        try:
            if plan.get("attendedDesktopStage"):
                self.show_desktop_password(name)
                self.announce("Queuekeeper: the V M is starting and needs you.")
            with self.running_guest(plan, name) as guest:
                python = self.check_bootstrap(guest, plan, recipe)
                if "replacesService" in plan:
                    try:
                        tart_desktop_service.replace_guest(
                            self.registry.path.parent, plan["profile"], recipe, plan["replacesService"]["payloadSha256"],
                            tart_bootstrap.desktop_password(self.registry.path.parent, name, admin=True),
                            lambda *words, **options: wire.call([installation["executable"], "exec", "-i", name, *python, *words],
                                                                env={**os.environ, "TART_HOME": str(self.storage)}, **options))
                    except tart_desktop_service.ServiceUnavailable as error:
                        raise GuestPrerequisiteUnavailable(str(error)) from None
                    service_replaced = True
                    print("The VM's desktop service was replaced.", file=sys.stderr, flush=True)
                installed = wire.call([installation["executable"], "exec", "-i", name, *python, "-c",
                                       tart_runner.STAGE, recipe["runnerSha256"],
                                       # A stage that failed after replacing the service left the earlier runner.
                                       *([recipe["previousService"]["runnerSha256"]] if "previousService" in recipe else [])],
                                      data=data, timeout=60,
                                      limit=65536, env={**os.environ, "TART_HOME": str(self.storage)})
                if installed.returncode or installed.stdout.strip() != b"installed":
                    raise ValueError("runner staging refused; check the dedicated login and installed artifact")
                if not guest("/usr/bin/shasum", "-a", "256", recipe["runnerPath"]).startswith(recipe["runnerSha256"] + " "):
                    raise ValueError("installed guest runner digest mismatch")
                tart_runner.check_executable(guest, recipe["runnerPath"])
                if picker is not None:
                    installed = wire.call([installation["executable"], "exec", "-i", name, *python,
                                           "-c", tart_picker.STAGE], data=picker, timeout=60, limit=65536,
                                          env={**os.environ, "TART_HOME": str(self.storage)})
                    if installed.returncode or installed.stdout.strip() != b"installed":
                        raise ValueError("picker staging refused; prepare a new owned candidate if incomplete")
                    tart_picker.verify_guest(guest, recipe["pickerArtifact"], python)
                if "desktopService" in recipe:
                    endpoint = self.desktop_endpoint(installation, name)
                    if plan.get("attendedDesktopStage"):
                        desktop_status = self.attended_desktop_status(recipe, endpoint)
                    else:
                        desktop_status = tart_desktop_service.verify_guest(recipe, endpoint)
                diagnostics = tart_runner.diagnostic(guest(recipe["runnerPath"], "baseline-diagnostics"),
                                                     version=recipe["runnerVersion"])
                if diagnostics["testIdentity"] != "confirmed":
                    raise GuestPrerequisiteUnavailable("guest runner could not verify the local standard test identity")
                if plan.get("bootstrapArtifacts") and diagnostics["transportParent"] != "confirmed":
                    raise GuestPrerequisiteUnavailable("the reviewed RPC-only guest agent is not the observed runner parent")
                if plan.get("mode") == host.FRESH_MODE:
                    try:
                        diagnostics = tart_runner.read_fresh(guest, recipe, keychain_digest=plan.get("keychainDiagnosticSha256"))
                    except ValueError:
                        # Keep only schema-validated observations, and never
                        # use them as successful staging evidence.
                        refusal_details = tart_runner.refusal_details(guest, python, diagnostics)
                        if diagnostics["visibleFileKeysEmpty"] == "refused":
                            keychains, keychain_failure = tart_runner.refusal_keychains(guest, python, recipe["xcodePath"],
                                                                     plan.get("keychainDiagnosticSha256"))
                            if keychains is not None:
                                refusal_details["fileKeychains"] = keychains
                        raise GuestPrerequisiteUnavailable("fresh-provisioning scoped observations did not meet the CLI contract") from None
            result = dict(plan, action="attended", diagnostics=diagnostics,
                          reason="runner staged; scoped diagnostics are not guest-wide qualification")
        except GuestPrerequisiteUnavailable as error:
            result = dict(plan, action="attended", reason=str(error))
            if diagnostics is not None:
                result["refusalDiagnostics"] = diagnostics
                if refusal_details:
                    result["refusalCategories"] = refusal_details
                if keychain_failure:
                    result["keychainDiagnosticFailure"] = keychain_failure
        except GuestAgentUnavailable:
            result = dict(plan, action="attended", reason="guest agent absent; use --prepare-bootstrap on the receiving Mac, then review a new --prepare-runner plan")
        except GuestStopUncertain:
            uncertain = True
            raise
        finally:
            # A failed stop or an ownership change retains the charge for recovery.
            if not uncertain:
                if not self.managed_origin(name, plan["profile"]):
                    raise ValueError("managed candidate ownership is uncertain; reservation retained")
                self.info(installation, name)
                if plan.get("mode") == host.FRESH_MODE:
                    if self.managed_origin(name, plan["profile"]) != origin:
                        raise ValueError("managed candidate ownership changed")
                    updated, before, after = origin, plan["baselineId"], self.inspect(installation, name)
                    if service_replaced:
                        updated = tart_provisioning.replaced_service(updated, before, after, plan["bootstrapArtifacts"], recipe)
                        before = after
                    if result is not None:
                        evidence = {"observations": result["diagnostics"]} if "diagnostics" in result else {}
                        updated = tart_provisioning.advance(updated, "staged" if evidence else "stage-check",
                                                            before, after, **evidence)
                    elif before != after:
                        # Without a record of this boot, the VM could never be staged again.
                        updated = tart_provisioning.advance(updated, "stage-interrupted", before, after)
                    if updated is not origin: self.write_origin(name, updated)
                self.clear(name)
        if desktop_status is not None:
            result["desktopStartingConditions"] = desktop_status["startingConditions"]
            result["desktopDiagnostics"] = tart_desktop_service.scoped_diagnostics(desktop_status)
            if missing := tart_desktop_service.missing(recipe, desktop_status): result["desktopMissing"] = missing
        return result

    def show_desktop_password(self, name):
        """Show the guest's passwords on the operator's own terminal, past any redirect of this command's output."""
        directory = self.registry.path.parent
        login = tart_bootstrap.desktop_password(directory, name)
        if login is None: return
        admin = tart_bootstrap.desktop_password(directory, name, admin=True)
        try:
            with open("/dev/tty", "w") as terminal:
                terminal.write(f"\nIf the VM shows its login window, sign in as qk-test with this password: {login}\n")
                if admin: terminal.write(f"If the VM asks for an administrator, use qk-admin with this password: {admin}\n")
                terminal.write("\n")
        except OSError:
            print(f"The qk-test password is in {tart_bootstrap.desktop_password_path(directory, name)}", file=sys.stderr)
            if admin:
                print(f"The qk-admin password is in {tart_bootstrap.desktop_password_path(directory, name, admin=True)}", file=sys.stderr)

    def announce(self, message):
        """Say a fixed sentence on this Mac, whose screen shows the guest. Nothing depends on it."""
        try:
            subprocess.run(["/usr/bin/say", message], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=15)
        except (OSError, subprocess.SubprocessError): pass

    def attended_desktop_status(self, recipe, endpoint):
        """Wait for the operator to sign in and grant what the profile needs, saying what is missing.

        Nothing is typed or granted for them. The guest is asked once to show the
        system's own permission questions. Every query is an independently
        authenticated challenge; a wrong answer is refused at once. When time runs
        out the last answer is returned with whatever it left unknown.
        """
        started = time.monotonic()
        remind, last, asked, answered, picker = 120, None, False, False, False
        while True:
            if processes.requested():
                raise GuestPrerequisiteUnavailable("attended desktop staging was canceled")
            try: status = tart_desktop_service.verify_guest(recipe, endpoint)
            except tart_desktop_service.ServiceUnavailable: status = None
            waited = time.monotonic() - started
            answered = answered or status is not None
            if status is not None:
                # While macOS's window-picker question is open, the guest does not record again.
                picker = picker or status.get("directCapture") == "refused"
                if picker and status.get("directCapture") != "confirmed": status = {**status, "directCapture": "refused"}
                missing = tart_desktop_service.missing(recipe, status)
                if not missing:
                    if status.get("directCapture") == "refused":
                        print("macOS asks in the VM about the window picker. Nobody has to answer: it does not ask again "
                              "after this shutdown.", file=sys.stderr, flush=True)
                        time.sleep(PICKER_QUESTION_WAIT)
                    return status
                if not asked and tart_desktop_service.signed_in(status):
                    # A guest that cannot show the questions leaves them to System Settings.
                    asked = tart_desktop_service.request_permissions(recipe, endpoint)
                if missing != last:
                    print("The VM still needs: " + "; ".join(missing), file=sys.stderr, flush=True)
                    last = missing
            elif not answered and waited >= SERVICE_ANSWER_WAIT:
                raise GuestPrerequisiteUnavailable("the VM's protected desktop service did not answer; "
                                                   "signing in does not change that, so inspect or replace this candidate")
            if waited >= DESKTOP_LOGIN_WAIT:
                if status is not None: return status
                raise GuestPrerequisiteUnavailable("the VM's protected desktop service stopped answering")
            if waited >= remind:
                remind += 300
                if last: self.announce("Queuekeeper: the V M still needs you. " + last[0] + ".")
            time.sleep(2)

    def qualify(self, plan, recipe, admission):
        installation, source = plan["installation"], plan["template"]
        name = "qk-probe-" + uuid.uuid4().hex
        self.record(plan, admission, name)
        path = self.vm(name)
        if path.exists(): raise ValueError("disposable clone name already exists")
        self.cli(installation, "clone", source, name, timeout=900)
        self.created(name)
        identity = self.inspect(installation, name)
        if identity == plan["baselineId"] or any(os.path.samefile(self.vm(source) / file, path / file) for file in FILES):
            raise ValueError("probe clone does not have separate writable state")
        incarnation = path.stat().st_ino, (path / "config.json").stat().st_ino
        uncertain = False
        try:
            measured = self.probe(plan, recipe, name)
        except GuestStopUncertain:
            uncertain = True
            raise
        finally:
            if uncertain:
                raise GuestStopUncertain("guest may still be running; reservation retained")
            if not path.is_dir() or incarnation != (path.stat().st_ino, (path / "config.json").stat().st_ino):
                raise ValueError("probe ownership is uncertain; reservation retained")
            self.info(installation, name)
            self.cli(installation, "delete", name)
            if path.exists(): raise ValueError("probe deletion is uncertain; reservation retained")
            # Clear the charge even if the measurement itself failed, but never activate it.
            if "measured" not in locals(): self.clear(name)
        try:
            if self.inspect(installation, source) != plan["baselineId"]:
                raise ValueError("baseline changed during clone verification")
            policy = recipe_at(self.registry.path.parent, plan["profile"])
            discovered = self.tool.plan({"parentId": plan["parentId"], "profile": plan["profile"],
                                         "network": plan["network"], "install": False})
            if tart.plan_id(policy) != plan["recipeId"] or discovered.get("installation") != installation:
                raise ValueError("operator recipe or Tart changed during clone verification")
        except (OSError, ValueError):
            self.clear(name)
            raise
        origin = self.managed_origin(source, plan["profile"])
        if origin:
            plan["managed"] = True
            if "image" in origin: measured["image"] = origin["image"]
            else: measured["sourceTemplate"] = origin["sourceTemplate"]
        if plan.get("mode") == host.FRESH_MODE:
            try:
                proof, _ = self.fresh_evidence(source, plan["profile"], recipe, installation, plan["baselineId"])
                if proof != plan["provisioningId"]:
                    raise ValueError("fresh-provisioning evidence changed during clone verification")
            except (OSError, ValueError):
                self.clear(name)
                raise
            measured.update(provisioningId=proof, mode=host.FRESH_MODE, unknownGuestFacts=list(host.UNKNOWN_FRESH_FACTS))
        measured["recipeId"] = plan["recipeId"]
        self.clear(name, plan, measured)
        return dict(plan, action="ready")

    @contextmanager
    def running_guest(self, plan, name):
        installation = plan["installation"]
        flags = ["--no-graphics", "--no-audio", "--no-usb-accessories", "--no-clipboard"]
        if not set(flags) <= set(installation.get("baselineRunOptions", [])):
            raise ValueError("Tart lacks the required guest isolation switches")
        if plan.get("attendedDesktopStage"):
            if plan.get("action") != "stage" or plan["network"] != "none" or not self.operator_console():
                raise ValueError("attended desktop staging needs the reviewed disconnected operator-console plan")
            flags.remove("--no-graphics")
        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        with left, right:
            # A disconnected data link permits no guest network traffic. The guest agent uses vsock.
            network = ["--net-fd", str(left.fileno())]
            child = subprocess.Popen([installation["executable"], "run", name, *flags, *network],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     pass_fds=(left.fileno(),), env={**os.environ, "TART_HOME": str(self.storage)})
            try:
                until = time.monotonic() + 180
                while True:
                    if child.poll() is not None: raise ValueError("guest boot failed")
                    try: self.cli(installation, "exec", name, "/usr/bin/true", timeout=5)
                    except ValueError:
                        if time.monotonic() >= until: raise GuestAgentUnavailable("guest agent unavailable; complete attended guest bootstrap") from None
                        time.sleep(2)
                    else: break
                if plan.get("runnerVersion") in tart_runner.PACKAGED_RUNNER_VERSIONS:
                    path = self.vm(name)
                    control = (path / "control.sock").lstat()
                    directory = path.lstat()
                    if (not stat.S_ISSOCK(control.st_mode) or control.st_uid != os.getuid()
                            or not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o077):
                        raise ValueError("Tart private guest control socket is unavailable")
                yield lambda *words, timeout=60: self.cli(installation, "exec", name, *words, timeout=timeout)
            finally:
                if child.poll() is None:
                    try:
                        self.cli(installation, "stop", name, timeout=60)
                        child.wait(timeout=60)
                    except (OSError, ValueError, subprocess.SubprocessError):
                        raise GuestStopUncertain("guest may still be running; reservation retained") from None

    def probe(self, plan, recipe, name):
        installation = plan["installation"]
        with self.running_guest(plan, name) as guest:
            try:
                guest_build = guest("/usr/bin/sw_vers", "-buildVersion")
                guest_version = guest("/usr/bin/sw_vers", "-productVersion")
            except ValueError: raise ValueError("guest macOS version or build unavailable") from None
            if guest_build != recipe["osBuild"]:
                raise ValueError("guest OS build mismatch")
            if guest_version.removesuffix(".0") != recipe["contract"]["os"][6:].removesuffix(".0"):
                raise ValueError("guest OS version mismatch")
            try: runner_digest = guest("/usr/bin/shasum", "-a", "256", recipe["runnerPath"])
            except ValueError: raise ValueError("approved guest runner is missing or unreadable") from None
            if not runner_digest.startswith(recipe["runnerSha256"] + " "):
                raise ValueError("guest runner digest mismatch")
            if recipe["runnerVersion"] in tart_runner.PACKAGED_RUNNER_VERSIONS:
                tart_runner.check_executable(guest, recipe["runnerPath"])
            try: xcode = guest(recipe["xcodePath"] + "/Contents/Developer/usr/bin/xcodebuild", "-version").splitlines()
            except ValueError: raise ValueError("approved guest Xcode is missing or could not start") from None
            if ("Build version " + recipe["xcodeBuild"] not in xcode or
                    "Xcode " + recipe["contract"]["toolchain"].removeprefix("xcode-") not in xcode):
                raise ValueError("guest Xcode build mismatch")
            uid = guest("/usr/bin/id", "-u")
            groups = guest("/usr/bin/id", "-Gn").split()
            if not uid.isdecimal() or int(uid) < 501 or not groups or {"wheel", "admin"} & set(groups):
                raise ValueError("guest qualification requires a standard test login")
            if guest(*tart_runner.GUEST_PYTHON, "-c", "import sys; print(sys.version_info >= (3, 14))") != "True":
                raise ValueError("guest qualification requires Python 3.14 or newer")
            # The pinned, operator-approved guest runner is responsible for measurements that
            # require the guest desktop or a particular login. Its only output is typed facts.
            if plan.get("mode") == host.FRESH_MODE:
                python = self.check_bootstrap(guest, plan, recipe)
                if "pickerArtifact" in recipe:
                    tart_picker.verify_guest(guest, recipe["pickerArtifact"], python)
                observed = tart_runner.read_fresh(guest, recipe, keychain_digest=plan.get("keychainDiagnosticSha256"))
                measured = {"runnerVersion": recipe["runnerVersion"], "observations": observed,
                            "osBuild": guest_build, "xcodeBuild": recipe["xcodeBuild"],
                            "runnerSha256": recipe["runnerSha256"]}
                if "desktop" in recipe:
                    measured["desktopProtocol"] = self.probe_desktop(installation, name, recipe, uid)
                return measured
            self.check_strict_import_admin(guest)
            if "pickerArtifact" in recipe:
                python = self.check_bootstrap(guest, plan, recipe)
                tart_picker.verify_guest(guest, recipe["pickerArtifact"], python)
            raw = guest(recipe["runnerPath"], "baseline-probe")
            try: observed = json.loads(raw)
            except ValueError: raise ValueError("guest baseline probe did not confirm permissions") from None
            expected = tart_probe.expected_fields(recipe, network=plan["network"])
            if not tart_probe.meets(observed, expected):
                raise ValueError("guest baseline probe did not meet the approved contract")
            if "desktop" in recipe:
                expected["desktopProtocol"] = self.probe_desktop(installation, name, recipe, uid)
            return {**expected, "osBuild": recipe["osBuild"], "xcodeBuild": recipe["xcodeBuild"],
                    "xcodePath": recipe["xcodePath"], "runnerPath": recipe["runnerPath"], "runnerSha256": recipe["runnerSha256"]}


    def desktop_endpoint(self, installation, name):
        def endpoint(args, *, data, timeout, interactive, restoring):
            return wire.call([installation["executable"], "exec", "-i", name, *args],
                             data=data, timeout=timeout, limit=65536,
                             env={**os.environ, "TART_HOME": str(self.storage)})
        return endpoint

    def probe_desktop(self, installation, name, recipe, uid):
        if uid != str(recipe["desktop"]["uid"]):
            raise ValueError("desktop qualification requires the dedicated standard login")
        endpoint = self.desktop_endpoint(installation, name)
        if "desktopService" in recipe:
            tart_desktop_service.verify_guest(recipe, endpoint)
            tart_desktop_service.open_target(recipe, endpoint)
        session = guest_desktop.Desktop(recipe, uuid.uuid4().hex, endpoint, time.monotonic() + 120)
        with session.guarded():
            session.probe_launcher()
        return guest_desktop.protocol(recipe)


def setup(request):
    host.environment_operator()
    fields = {"parentId", "profile", "ipsw", "template", "network", "recover", "planId"}
    if (not isinstance(request, dict) or not fields <= set(request) <= fields | {"prepare", "stage", "bootstrap", "quarantine", "confirm", "delete"} or
            type(request.get("quarantine", False)) is not bool or (request.get("quarantine") and not request["recover"]) or
            type(request.get("prepare", False)) is not bool or type(request.get("stage", False)) is not bool or
            type(request.get("bootstrap", False)) is not bool or type(request.get("confirm", False)) is not bool or
            type(request.get("delete", False)) is not bool or
            sum(request.get(key, False) for key in ("prepare", "stage", "bootstrap", "confirm", "delete")) > 1 or
            (any(request.get(key) for key in ("prepare", "stage", "bootstrap", "confirm", "delete")) and
             (request["recover"] or request["ipsw"] is not None)) or
            not request["parentId"] or request["network"] not in (None, "none") or
            type(request["recover"]) is not bool or
            not ((request["recover"] and request["ipsw"] is None and request["template"] is None) or
                 (not request["recover"] and ((request["ipsw"] in ("latest", "approved") and request["template"] is None) or
                  (request["ipsw"] is None and label(request["template"]))))) or
            (request["planId"] is not None and (not isinstance(request["planId"], str) or not SHA.fullmatch(request["planId"])))):
        raise ValueError("invalid Tart baseline setup request")
    host.environment_key("tart", request["profile"])
    registry = host.EnvironmentRegistry(request["parentId"])
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    base = Baselines(registry, home)
    if request["recover"]: result = base.recover(request)
    elif request.get("confirm"): result = base.confirm_identity(request)
    elif request.get("delete"): result = base.delete_candidate(request)
    else: result = base.apply(request, request["planId"]) if request["planId"] else base.plan(request)
    return dict(result, planId=tart.plan_id(result))


if __name__ == "__main__":
    try:
        request = json.loads(sys.argv[1])
        if "restartProof" in request:
            host.environment_operator()
            registry = host.EnvironmentRegistry(request["parentId"])
            home = Path(pwd.getpwuid(os.getuid()).pw_dir)
            answer = Baselines(registry, home).recovery_plan({"profile": request["restartProof"]}, before_restart=True)
        elif "xcodeLicense" in request:
            host.environment_operator()
            _, profile = host.environment_key("tart", request["xcodeLicense"])
            directory = host.EnvironmentRegistry(host.hardware_id()).path.parent
            answer = dict(tart_bootstrap.xcode_license(directory, profile, recipe_at(directory, profile)["xcodeBuild"],
                                                       request.get("record")), action="license")
        elif request.get("bootstrap") and request.get("planId"):
            with processes.forwarding_signals(), processes.self_stopping():
                answer = setup(request)
        else:
            answer = setup(request)
        print(json.dumps(answer, indent=2))
        sys.exit(2 if answer["action"] == "pending" and request.get("planId") else 0)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        # Provider errors use controlled reasons; OS errors can contain local paths or raw output.
        print(json.dumps({"error": str(error) if isinstance(error, ValueError) else "baseline setup could not confirm its outcome"}))
        sys.exit(2)
