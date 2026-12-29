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
import subprocess
import sys
import tempfile
import time

from queuekeeper import offload_host as host
from . import desktop_service, guest_desktop, tart_bootstrap, tart_picker, tart_runner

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


def earlier(recipe):
    """The recipe as it was for the service that this one replaces: only the runner and the service differ."""
    previous = recipe["previousService"]
    if (not isinstance(previous, dict) or set(previous) != {"runnerVersion", "runnerSha256", "desktopService"}
            or previous["runnerVersion"] not in tart_runner.PACKAGED_RUNNER_VERSIONS
            or not isinstance(previous["runnerSha256"], str) or not SHA.fullmatch(previous["runnerSha256"])):
        raise ValueError("invalid record of the earlier desktop service")
    approval(previous["desktopService"])
    return {**{key: value for key, value in recipe.items() if key != "previousService"}, **previous}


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


def replacement_materials(directory, profile, recipe, materials):
    """The candidate's reviewed materials with the service and installer that replace its earlier ones."""
    artifacts = tart_bootstrap.approved(directory, profile, only=tart_bootstrap.DESKTOP_FILES)
    replaced = {**materials, **{name: {"sha256": artifacts[key]["sha256"], "size": artifacts[key]["size"]}
                                for key, name in tart_bootstrap.DESKTOP_FILES.items()}}
    verify_materials(recipe, replaced)
    return replaced


# Runs as qk-test in the attended guest. Its one input holds the administrator's password, so nothing it reads from the
# terminal is ever printed: it answers with one fixed word.
REPLACE = r"""
import json, os, pty, re, select, shlex, shutil, signal, sys, tempfile, time
LOAD = ("import hashlib, sys; raw = open(sys.argv[1], 'rb').read(); "
        "hashlib.sha256(raw).hexdigest() == sys.argv[2] or sys.exit(3); "
        "sys.argv = [sys.argv[1], *sys.argv[3:]]; exec(compile(raw, 'install-desktop.py', 'exec'), {'__name__': '__main__'})")
ASK = "qk-administrator-password:"
request = json.loads(sys.stdin.buffer.read())
password = request["password"].encode() + b"\n"
folder = tempfile.mkdtemp(prefix="qk-service-", dir="/private/tmp")
answer, pid = "unanswered", None
try:
    for name in ("payload", "installer"):
        with open(os.path.join(folder, name), "x") as stream: stream.write(request[name])
    command = ["/usr/bin/sudo", "-k", "-p", ASK, "--", request["python"], "-I", "-S", "-c", LOAD,
               os.path.join(folder, "installer"), request["installerSha256"], "replace",
               os.path.join(folder, "payload"), request["payloadSha256"], request["previousSha256"]]
    pid, terminal = pty.fork()
    if pid == 0: os.execv("/usr/bin/su", ["su", "qk-admin", "-c", "exec " + shlex.join(command)])
    seen, asked, end = b"", 0, time.monotonic() + 150
    while time.monotonic() < end:
        if not select.select([terminal], [], [], 1)[0]: continue
        try: read = os.read(terminal, 4096)
        except OSError: read = b""
        if not read:
            _, status = os.waitpid(pid, 0)
            pid = None
            answer = "replaced" if status == 0 and b"desktop service operation completed" in seen else (
                "not-started" if b"did not start" in seen else "refused" if asked == 2 else "password")
            break
        seen = (seen + read)[-4096:]
        prompt = re.search(rb"assword:\s*$", seen) if asked == 0 else seen.endswith(ASK.encode())
        if prompt:
            if asked == 2:
                answer = "password"
                break
            os.write(terminal, password)
            asked, seen = asked + 1, b""
finally:
    if pid:
        os.kill(pid, signal.SIGHUP)
        os.close(terminal)
    shutil.rmtree(folder, ignore_errors=True)
print(answer)
"""
REFUSED = {"password": "the VM did not accept its recorded qk-admin password",
           "refused": "the VM's desktop service is not the reviewed earlier one, or it was in use",
           "not-started": "the VM's new desktop service was installed but did not start",
           "unanswered": "the VM did not finish replacing its desktop service"}


def replace_guest(directory, profile, recipe, previous, password, execute):
    """Have the attended guest replace exactly its earlier service, as its administrator. ServiceUnavailable says why not."""
    service = approval(recipe["desktopService"])
    artifacts = tart_bootstrap.approved(directory, profile, only=tart_bootstrap.DESKTOP_FILES)
    raw = {key: Path(artifacts[key]["path"]).read_bytes() for key in tart_bootstrap.DESKTOP_FILES}
    if digest(raw["desktop-service"]) != service["payloadSha256"] or digest(raw["desktop-installer"]) != service["installerSha256"]:
        raise ValueError("review the approved offline desktop service payload and installer")
    config = json.loads(base64.b64decode(json.loads(raw["desktop-service"])["config.json"]))
    request = {"password": password, "payload": raw["desktop-service"].decode("ascii"),
               "installer": raw["desktop-installer"].decode("utf-8"), "python": config["python"]["path"],
               "payloadSha256": service["payloadSha256"], "installerSha256": service["installerSha256"],
               "previousSha256": previous}
    try: result = execute("-c", REPLACE, data=json.dumps(request).encode(), timeout=180, limit=4096)
    except TimeoutError: raise ServiceUnavailable(REFUSED["unanswered"]) from None
    answer = result.stdout.decode("ascii", "replace").strip()
    if result.returncode or answer != "replaced":
        raise ServiceUnavailable(REFUSED.get(answer, REFUSED["unanswered"]))


def write_private(path, value):
    """Replace one of the operator's private JSON files whole."""
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".service-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(json.dumps(value, indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise


def update(directory, profile):
    """Build this version's runner and service for a set-up desktop profile, and approve them in its recipe in place of
    the ones its VM has. The VM itself changes at its next --prepare-runner."""
    from . import tart_provisioning
    baselines = directory / "tart-baselines"
    path, manifest = baselines / (profile + ".json"), baselines / (profile + "-bootstrap.json")
    for private in (path, manifest):
        info = private.lstat()
        if private.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("the profile's recipe and bootstrap manifest must be your own private files")
    recipe, entries = json.loads(path.read_text()), json.loads(manifest.read_text())
    current = {key: recipe[key] for key in ("runnerVersion", "runnerSha256", "desktopService")}
    approval(current["desktopService"])
    if not isinstance(recipe.get("template"), str) or not host.LABEL.fullmatch(recipe["template"]):
        raise ValueError("the recipe names no VM to update")
    policy = json.loads((baselines / (recipe["template"] + ".json")).read_text())["freshProvisioning"]["policyId"]
    if policy != tart_provisioning.policy(recipe):
        # An update that was approved and never applied: the VM still has the one before it.
        if "previousService" not in recipe or policy != tart_provisioning.policy(earlier(recipe)):
            raise ValueError("the VM was not set up with this recipe")
        previous = recipe["previousService"]
    else: previous = current
    payload = json.loads(Path(entries["desktop-service"]["path"]).read_bytes())
    python = json.loads(base64.b64decode(payload["config.json"]))["python"]
    if python["sha256"] != current["desktopService"]["pythonSha256"]:
        raise ValueError("the earlier payload names another Python than the recipe")
    runner = baselines / tart_runner.RUNNER_VERSION
    native = digest(tart_runner.artifact_bytes(runner)) if runner.exists() else tart_runner.build(runner)
    if (current["runnerVersion"] == tart_runner.RUNNER_VERSION and native == current["runnerSha256"]
            and digest(SOURCE.read_bytes()) == current["desktopService"]["serviceSha256"]
            and digest(BOOTSTRAP.read_bytes()) == current["desktopService"]["bootstrapSha256"]):
        return False
    recipe = {**{key: value for key, value in recipe.items() if key != "previousService"},
              "runnerVersion": tart_runner.RUNNER_VERSION, "runnerSha256": native}
    folder = Path(tempfile.mkdtemp(prefix=profile + "-service-", dir=baselines)).resolve()
    build(folder, recipe, runner, python["path"], python["sha256"], current["desktopService"]["agentSha256"])
    recipe.update(desktopService=json.loads((folder / APPROVAL).read_bytes()), previousService=previous)
    for key, name in tart_bootstrap.DESKTOP_FILES.items():
        entries[key] = {"path": str(folder / name), "sha256": digest((folder / name).read_bytes())}
    write_private(manifest, entries)
    write_private(path, recipe)
    return True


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
    # Refused means that macOS has just asked about the window picker. It asks once: the next boot records without it.
    if not needed and "screen-capture" in recipe["guiGrants"] and status.get("directCapture") not in ("confirmed", "refused"):
        needed.append("answer or close whatever macOS shows in the VM, so that it can record its screen once")
    if (not needed and recipe["desktop"]["mode"] == "books"
            and status.get("booksAccountMenu") not in ("sign-in-shown", "sign-out-shown")):
        needed.append("open Books in the VM")
    if not needed and status.get("signingIdentity") != "absent":
        needed.append("restart the VM if this stays: its login keychain cannot be read")
    return needed


WAITING = {"service": "its protected desktop service", "sign-in": "qk-test to be signed in",
           "system-window": "a macOS notification or question to leave the screen", "app": "the test app to open",
           "window": "the test app to show a window", "front": "the test app's one window to be in front, uncovered"}


# How long the test app must stay in front before a test may start. A clone that is still starting can refuse the guard
# just after the app's window appears, though nothing takes its place, and a clone's only lease is then used up. In
# slowed clones that happened without this wait and not with it (#586); why the guard is lost there is not known.
STEADY_SECONDS = 5


def open_target(recipe, endpoint, *, seconds=120, steady=STEADY_SECONDS):
    """Have a fresh clone open the approved app, which nobody is there to do, and wait until it stays in front.
    Refuses with what it still waits for."""
    if recipe["desktop"]["mode"] != "ui": return
    end, waiting = time.monotonic() + seconds, WAITING["service"]
    verified, since = False, None
    while True:
        challenge = os.urandom(16).hex()
        request = guest_desktop.signed_request(recipe, {"operation": "open", "challenge": challenge})
        try:
            result = endpoint([recipe["runnerPath"], "desktop-v1"], data=desktop_service.canonical(request),
                              timeout=30, interactive=True, restoring=False)
        except TimeoutError:
            result = None
        ready = False
        if result is not None and not result.returncode:
            if len(result.stdout) > desktop_service.LIMIT:
                raise ValueError("protected desktop service answer exceeds its limit")
            reply = guest_desktop.signed_reply(recipe, json.loads(result.stdout), "open")
            guest_desktop.require(reply, challenge=challenge)
            answer = reply.get("waiting")
            if answer == "nothing":
                # Whatever checked the service before may have asked it before anyone was signed in.
                try:
                    verified = verified or verify_guest(recipe, endpoint).get("signingIdentity") == "absent"
                    ready, waiting = verified, "its login keychain to be readable"
                except ServiceUnavailable: waiting = WAITING["service"]
            elif answer in WAITING: waiting = WAITING[answer]
            else: raise ValueError("unknown guest desktop answer")
        if not ready: since = None
        else:
            now = time.monotonic()
            if since is None: since = now
            if now - since >= steady: return
            waiting = "the test app to stay in front"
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
    reply = guest_desktop.signed_reply(recipe, json.loads(result.stdout), "status")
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


def update_main(words):
    parser = argparse.ArgumentParser(prog="tart_desktop_service update", description=update.__doc__)
    parser.add_argument("profile")
    args = parser.parse_args(words)
    try:
        if not host.LABEL.fullmatch(args.profile): raise ValueError("invalid profile name")
        if update(host.EnvironmentRegistry().path.parent, args.profile):
            print(f"{args.profile}'s recipe now names the new desktop service. Its VM runs no tests until you review and "
                  "apply --prepare-runner, which replaces the service in the VM, and qualify it again.")
        else: print(f"{args.profile}'s recipe already names this version's desktop service.")
        return 0
    except ValueError as error: print(f"desktop service update refused: {error}", file=sys.stderr)
    except (OSError, TypeError, KeyError, subprocess.SubprocessError):
        print("desktop service update refused: the recipe, its VM's record or its artifacts are missing or unreadable", file=sys.stderr)
    return 2


def main():
    if sys.argv[1:2] == ["update"]: return update_main(sys.argv[2:])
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
