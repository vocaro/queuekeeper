"""Prepare the operator-reviewed offline guest desktop service payload.

Build only; this module never installs, contacts a VM or starts a service.
"""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time

from . import desktop_service, guest_desktop, tart_picker, tart_runner

PAYLOAD = "desktop-service.json"
INSTALLER = "install-desktop.py"
APPROVAL = "desktop-service-approval.json"
SHA = re.compile(r"[0-9a-f]{64}")
SOURCE = Path(__file__).with_name("desktop_service.py")
INSTALL_SOURCE = Path(__file__).with_name("desktop_install.py")
BOOTSTRAP = Path(__file__).with_name("tart_guest.py")


def approval(value):
    if (not isinstance(value, dict) or set(value) != {"key", "payloadSha256", "installerSha256",
                                                      "serviceSha256", "bootstrapSha256", "pythonSha256", "agentSha256"}
            or any(not isinstance(digest, str) or not SHA.fullmatch(digest) for digest in value.values())):
        raise ValueError("invalid private desktop service approval")
    return value


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def write_new(path, raw):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as stream:
        stream.write(raw)


def build(directory, recipe, runner, python, python_sha256, agent_sha256, *, key=None):
    guest_desktop.protocol(recipe)
    if (not directory.is_dir() or directory.is_symlink() or directory.stat().st_uid != os.getuid()
            or directory.stat().st_mode & 0o077 or recipe["runnerVersion"] != tart_runner.RUNNER_VERSION
            or recipe["runnerPath"] != tart_runner.GUEST_PATH or not Path(python).is_absolute()
            or not SHA.fullmatch(python_sha256) or not SHA.fullmatch(agent_sha256)):
        raise ValueError("use a private directory and the approved current runner and guest Python")
    native = tart_runner.artifact_bytes(runner)
    if digest(native) != recipe["runnerSha256"]:
        raise ValueError("runner artifact differs from approved recipe")
    service, bootstrap, installer = SOURCE.read_bytes(), BOOTSTRAP.read_bytes(), INSTALL_SOURCE.read_bytes()
    config = {"key": key or secrets.token_hex(32), "policy": recipe["desktop"],
              "runner": {"path": recipe["runnerPath"], "sha256": digest(native)},
              "python": {"path": python, "sha256": python_sha256},
              "serviceSha256": digest(service), "bootstrapSha256": digest(bootstrap), "agentSha256": agent_sha256}
    files = {"runner": native, "service.py": service, "bootstrap.py": bootstrap}
    if recipe["desktop"]["mode"] == "picker":
        picker = json.loads(tart_picker.payload(recipe["pickerArtifact"]))
        if picker["manifest"]["version"] != tart_picker.PICKER_VERSION:
            raise ValueError("the protected broker requires a command-capable picker artifact")
        config["pickerManifest"] = picker["manifest"]
        files.update({"picker.app/" + name: base64.b64decode(raw, validate=True)
                      for name, raw in picker["data"].items()})
    files["config.json"] = desktop_service.canonical(config)
    payload = desktop_service.canonical({name: base64.b64encode(raw).decode("ascii") for name, raw in files.items()})
    record = approval({"key": config["key"], "payloadSha256": digest(payload), "installerSha256": digest(installer),
                       "serviceSha256": digest(service), "bootstrapSha256": digest(bootstrap),
                       "pythonSha256": python_sha256, "agentSha256": agent_sha256})
    for name, raw in ((PAYLOAD, payload), (INSTALLER, installer), (APPROVAL, desktop_service.canonical(record))):
        write_new(directory / name, raw)
    return {key: value for key, value in record.items() if key != "key"}


def verify_materials(recipe, materials):
    if "desktopService" not in recipe:
        if materials and ({PAYLOAD, INSTALLER} & set(materials)):
            raise ValueError("desktop service artifacts need a matching private desktop approval")
        return
    service = approval(recipe["desktopService"])
    if (not materials or materials.get(PAYLOAD, {}).get("sha256") != service["payloadSha256"]
            or materials.get(INSTALLER, {}).get("sha256") != service["installerSha256"]
            or materials.get("tart-guest-agent", {}).get("sha256") != service["agentSha256"]):
        raise ValueError("review the approved offline desktop service payload and installer")


def starting_conditions(mode, observed):
    # Old pinned brokers do not report this diagnostic. Their existing
    # independent reservation checks still apply; missing evidence is unknown.
    unknown = {"brokerLease": "unknown", "loginContinuity": "unknown", "applicationHistory": "unknown"}
    if mode == "books":
        unknown.update(booksAccount="unknown", booksSync="unknown", booksLibrary="unknown")
    if mode == "picker":
        unknown.update(documentsConsent="unknown", notificationSuppression="unknown", panelOwnership="unknown")
    if observed is None:
        return unknown
    if (not isinstance(observed, dict) or set(observed) != set(unknown)
            or observed["brokerLease"] not in ("no-lease-record", "restored", "unresolved")
            or observed["loginContinuity"] not in ("matched", "changed", "unknown")
            or any(observed[name] != "unknown" for name in unknown if name not in {"brokerLease", "loginContinuity"})):
        raise ValueError("invalid protected desktop starting-condition evidence")
    if observed["brokerLease"] != "no-lease-record":
        raise ValueError("protected desktop broker already has a lease; prepare a new candidate or dispose of the clone")
    if observed["loginContinuity"] == "changed":
        raise ValueError("dedicated login differs from the protected broker checkpoint")
    return observed


def scoped_diagnostics(status):
    """Return only fixed native observations, including a refused setup."""
    readiness = {"confirmed", "refused", "unknown"}
    allowed = {key: readiness for key in ("testConsole", "displayAwake", "unlocked", "accessibilityPreflight", "capturePreflight",
                                                "automationPreflight", "directCapture")}
    allowed.update(continuousGuard={"unavailable"}, signingIdentity={"absent", "present", "unknown"},
                   booksAccountMenu={"sign-in-shown", "sign-out-shown", "unknown"},
                   booksLibrary={"unknown"}, booksSync={"unknown"}, voicePublication={"readable", "unknown"})
    return {name: status[name] for name, values in allowed.items()
            if isinstance(status.get(name), str) and status[name] in values}


def signed_in(status):
    return all(status.get(key) == "confirmed" for key in ("testConsole", "unlocked", "displayAwake"))


def missing(recipe, status):
    """What the operator still has to do in the guest, in order; nothing when it is ready."""
    if not signed_in(status): return ["sign in to the VM as qk-test"]
    names = {"accessibility": ("accessibilityPreflight", "allow Accessibility in the VM's System Settings, "
                               "which macOS 27 calls System & App Protection Override"),
             "screen-capture": ("capturePreflight", "allow Screen Recording in the VM's System Settings"),
             "automation": ("automationPreflight", "allow the VM's Automation question for the test app")}
    needed = [text for grant, (key, text) in names.items() if grant in recipe["guiGrants"] and status.get(key) != "confirmed"]
    if not needed and "screen-capture" in recipe["guiGrants"] and status.get("directCapture") != "confirmed":
        needed.append("click Allow when the VM asks to bypass the window picker")
    if (not needed and recipe["desktop"]["mode"] == "books"
            and status.get("booksAccountMenu") not in ("sign-in-shown", "sign-out-shown")):
        needed.append("open Books in the VM")
    if not needed and status.get("signingIdentity") != "absent":
        needed.append("restart the VM if this stays: its login keychain cannot be read")
    return needed


WAITING = {"service": "its protected desktop service", "sign-in": "qk-test to be signed in",
           "system-window": "a macOS notification or question to leave the screen", "app": "the test app to open",
           "window": "the test app to show a window", "front": "the test app's one window to be in front, uncovered"}


def open_target(recipe, endpoint, *, seconds=120):
    """Have a fresh clone open the approved app, which nobody is there to do. Refuses with what it still waits for."""
    if recipe["desktop"]["mode"] != "ui": return
    end, waiting = time.monotonic() + seconds, WAITING["service"]
    while True:
        challenge = os.urandom(16).hex()
        request = guest_desktop.signed_request(recipe, {"operation": "open", "challenge": challenge})
        try:
            result = endpoint([recipe["runnerPath"], "desktop-v1"], data=desktop_service.canonical(request),
                              timeout=30, interactive=True, restoring=False)
        except TimeoutError:
            result = None
        if result is not None and not result.returncode:
            if len(result.stdout) > desktop_service.LIMIT:
                raise ValueError("protected desktop service answer exceeds its limit")
            reply = guest_desktop.signed_reply(recipe, json.loads(result.stdout))
            guest_desktop.require(reply, challenge=challenge)
            answer = reply.get("waiting")
            if answer == "nothing":
                # Whatever checked the service before may have asked it before anyone was signed in.
                try:
                    if verify_guest(recipe, endpoint).get("signingIdentity") == "absent": return
                    waiting = "its login keychain to be readable"
                except ServiceUnavailable: waiting = WAITING["service"]
            elif answer in WAITING: waiting = WAITING[answer]
            else: raise ValueError("unknown guest desktop answer")
        if time.monotonic() >= end:
            raise ValueError("the guest's screen was not ready for a test: it still waited for " + waiting)
        time.sleep(1)


def request_permissions(recipe, endpoint):
    """Have the guest show macOS's own permission questions. The operator answers them; True once it was asked."""
    challenge = os.urandom(16).hex()
    request = guest_desktop.signed_request(recipe, {"operation": "permissions", "challenge": challenge})
    try:
        result = endpoint([recipe["runnerPath"], "desktop-v1"], data=desktop_service.canonical(request),
                          timeout=30, interactive=True, restoring=False)
    except TimeoutError:
        return False
    if result.returncode or len(result.stdout) > desktop_service.LIMIT: return False
    reply = desktop_service.unseal(recipe["desktopService"]["key"], json.loads(result.stdout))
    return reply == {"challenge": challenge, "asked": True}


class ServiceUnavailable(ValueError):
    """The guest service gave no answer, as before it listens. A wrong answer is never this."""


def verify_guest(recipe, endpoint):
    service = approval(recipe["desktopService"])
    challenge = os.urandom(16).hex()
    request = guest_desktop.signed_request(recipe, {"operation": "status", "challenge": challenge})
    try:
        result = endpoint([recipe["runnerPath"], "desktop-v1"], data=desktop_service.canonical(request),
                          timeout=30, interactive=True, restoring=False)
    except TimeoutError:
        raise ServiceUnavailable("protected desktop service unavailable") from None
    if result.returncode:
        raise ServiceUnavailable("protected desktop service unavailable")
    if len(result.stdout) > desktop_service.LIMIT:
        raise ValueError("protected desktop service answer exceeds its limit")
    reply = guest_desktop.signed_reply(recipe, json.loads(result.stdout))
    guest_desktop.require(reply, challenge=challenge, protected=True, runnerSha256=recipe["runnerSha256"],
                          serviceSha256=service["serviceSha256"], bootstrapSha256=service["bootstrapSha256"],
                          pythonSha256=service["pythonSha256"], agentSha256=service["agentSha256"])
    if recipe["desktop"]["mode"] == "picker":
        guest_desktop.require(reply, pickerManifest=recipe["pickerArtifact"]["manifest"])
    console = reply.get("console")
    if not isinstance(console, dict):
        raise ValueError("protected desktop console diagnostics unavailable")
    if console.get("signingIdentity") == "present":
        raise ValueError("the VM holds a signing identity, which a test VM must not have; remove it, or prepare a new candidate")
    return {**console, "startingConditions": starting_conditions(recipe["desktop"]["mode"], reply.get("startingConditions"))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("recipe", type=Path)
    parser.add_argument("runner", type=Path)
    parser.add_argument("--python", required=True)
    parser.add_argument("--python-sha256", required=True)
    parser.add_argument("--agent-sha256", required=True)
    args = parser.parse_args()
    try:
        result = build(args.directory, json.loads(args.recipe.read_text()), args.runner,
                       args.python, args.python_sha256, args.agent_sha256)
        print(json.dumps(result, indent=2))
        return 0
    except (OSError, TypeError, KeyError, ValueError):
        print("desktop service payload build refused", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
