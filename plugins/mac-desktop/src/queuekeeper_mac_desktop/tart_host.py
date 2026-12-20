"""Operator-only Tart discovery and archive setup on a physical Mac; no guest operations.

This standard-library host program is also sent over SSH by remote.ask. Keep it runnable
with the receiving Mac's Python 3.9, independent of the toolkit or project installed there.
"""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import plistlib
import pwd
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request


VERSION = 1
RELEASE = {
    "version": "2.43.0",
    "url": "https://github.com/openai/tart/releases/download/2.43.0/tart.tar.gz",
    # Independently published by openai/homebrew-tools, Formula/tart.rb for 2.43.0.
    "sha256": "5816bc7d7c292bea1255a0f6a394d3765b07fe776ed899cf8e8de4459a2c1411",
    # openai/tart at 2.43.0, .ci/sign-release.sh and Resources/Info.plist.
    "team": "9M2P8L4D89", "identifier": "com.github.cirruslabs.tart",
}
EXECUTABLE = Path("tart.app/Contents/MacOS/tart")
REQUIRED_COMMANDS = ("clone", "create", "delete", "get", "ip", "list", "run", "stop")
MAX_ARCHIVE = 256 * 1024 * 1024
MAX_MEMBERS = 2048
OPERATOR_MARKERS = ("QUEUEKEEPER_PROJECT_CHECKOUT", "QUEUEKEEPER_RESOURCE_TOKEN", "QUEUEKEEPER_SELF_LANE",
                    "QUEUEKEEPER_LANE", "QUEUEKEEPER_DISPATCHED_FROM", "QUEUEKEEPER_QUEUE_GATE",
                    "QUEUEKEEPER_MERGE_QUEUE_ROUND", "QUEUEKEEPER_QUEUE_PUSH", "QUEUEKEEPER_TRIAL")


def command(words):
    try:
        result = subprocess.run([str(word) for word in words], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        raise ValueError(f"could not run {Path(words[0]).name}") from None
    if result.returncode:
        raise ValueError(f"{Path(words[0]).name} refused the check (exit {result.returncode})")
    return result.stdout.strip()


def hardware_id():
    if os.environ.get("QUEUEKEEPER_HARDWARE_UUID"):
        return os.environ["QUEUEKEEPER_HARDWARE_UUID"]
    found = re.search(r'"IOPlatformUUID"\s*=\s*"([0-9A-Fa-f-]+)"',
                      command(["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"]))
    return found.group(1).upper() if found else None


def host_platform():
    return {"macOS": platform.mac_ver()[0],
            "appleSilicon": command(["/usr/sbin/sysctl", "-in", "hw.optional.arm64"]) == "1",
            "virtualization": command(["/usr/sbin/sysctl", "-in", "kern.hv_support"]) == "1"}


def digest(path, *, deadline=None):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("Tart fingerprint timed out")
            checksum.update(block)
    return checksum.hexdigest()


def plan_id(plan):
    return hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def download(release, destination):
    # The expected digest is fixed in the reviewed toolkit, not read from the server.
    with urllib.request.urlopen(release["url"], timeout=60) as source, destination.open("xb") as output:
        if not source.geturl().startswith("https://"):
            raise ValueError("Tart archive redirected outside HTTPS")
        size = 0
        while True:
            chunk = source.read(1024 * 1024)
            if not chunk: break
            size += len(chunk)
            if size > MAX_ARCHIVE: raise ValueError("Tart archive exceeds the download size limit")
            output.write(chunk)
    if digest(destination) != release["sha256"]:
        raise ValueError("Tart archive SHA-256 mismatch")


def extract(archive, destination):
    """Write only directories and ordinary files to a new private tree."""
    seen, total = set(), 0
    with tarfile.open(archive, "r:gz") as contents:
        for member in contents:
            name = PurePosixPath(member.name)
            if not name.parts and member.isdir(): continue
            if (name.is_absolute() or ".." in name.parts or not name.parts or name in seen or
                    not (member.isdir() or member.isfile()) or len(seen) >= MAX_MEMBERS):
                raise ValueError("unsafe member in Tart archive")
            seen.add(name)
            total += member.size
            if total > MAX_ARCHIVE: raise ValueError("Tart archive exceeds the extracted size limit")
            target = destination.joinpath(*name.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with contents.extractfile(member) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                target.chmod(0o700 if member.mode & 0o111 else 0o600)


def validate_bundle(directory, release):
    bundle = directory / "tart.app"
    executable = directory / EXECUTABLE
    profile = bundle / "Contents/embedded.provisionprofile"
    try:
        with (bundle / "Contents/Info.plist").open("rb") as stream:
            info = plistlib.load(stream)
        if (info.get("CFBundleIdentifier") != release["identifier"] or info.get("CFBundleExecutable") != "tart" or
                not profile.is_file() or not profile.stat().st_size or not executable.is_file() or
                not os.access(executable, os.X_OK)):
            raise ValueError("missing or invalid Tart bundle metadata")
    except (OSError, plistlib.InvalidFileException, AttributeError):
        raise ValueError("missing or invalid Tart bundle metadata") from None
    requirement = (f'anchor apple generic and identifier "{release["identifier"]}" and '
                   f'certificate leaf[subject.OU] = "{release["team"]}" and '
                   'certificate leaf[field.1.2.840.113635.100.6.1.13] exists')
    command(["/usr/bin/codesign", "--verify", "--deep", "--strict", "-R=" + requirement, bundle])
    command(["/usr/sbin/spctl", "--assess", "--type", "execute", bundle])


def probe(executable, origin, network):
    """Read the actual CLI, without listing or touching any guest. The caller trusts external paths as operator policy."""
    resolved = executable.resolve(strict=True)
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise ValueError("Tart is not an executable file")
    identity = digest(resolved)
    version = command([resolved, "--version"])
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or int(version.split(".")[0]) < 2:
        raise ValueError("Tart version 2 or later is required")
    help_text = command([resolved, "--help"])
    capabilities = [name for name in REQUIRED_COMMANDS if re.search(r"(?m)^\s+" + name + r"\s", help_text)]
    options = command([resolved, "run", "--help"])
    flags = [flag for flag in ("--no-graphics", "--net-fd", "--net-softnet", "--provisioning-opts", "--vsock-socket", "--dir")
             if re.search(re.escape(flag) + r"(?:\s|[=,]|$)", options)]
    required_flag = "--net-softnet" if network == "outbound" else "--net-fd"
    if set(capabilities) != set(REQUIRED_COMMANDS) or any(flag not in flags for flag in ("--no-graphics", required_flag)):
        raise ValueError("Tart does not advertise the commands and network options needed by this setup")
    if digest(resolved) != identity or executable.resolve(strict=True) != resolved:
        raise ValueError("Tart executable changed during discovery")
    baseline_commands = [name for name in ("exec",) if re.search(r"(?m)^\s+" + name + r"\s", help_text)]
    baseline_options = [flag for flag in ("--no-graphics", "--no-audio", "--no-usb-accessories", "--no-clipboard")
                        if re.search(re.escape(flag) + r"(?:\s|[=,]|$)", options)]
    return {"origin": origin, "executable": str(resolved), "sha256": identity, "version": version,
            "commands": capabilities, "runOptions": flags, "baselineCommands": baseline_commands,
            "baselineRunOptions": baseline_options}


class Tart:
    def __init__(self, directory, home):
        self.directory = directory
        self.home = home
        self.root = directory / "tart"
        self.active = self.root / "active.json"

    def settings(self):
        try:
            value = json.loads((self.directory / "tart-settings.json").read_text())
        except FileNotFoundError:
            value = {}
        if (not isinstance(value, dict) or set(value) - {"enabled", "allowInstall", "executable"} or
                any(type(value.get(key, True)) is not bool for key in ("enabled", "allowInstall")) or
                ("executable" in value and (not isinstance(value["executable"], str) or
                                            not Path(value["executable"]).is_absolute()))):
            raise ValueError("invalid operator tart-settings.json (executable must be an absolute path)")
        return value

    def generation(self):
        try:
            name = json.loads(self.active.read_text())
        except FileNotFoundError:
            return None
        if not isinstance(name, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+-[a-zA-Z0-9_-]+", name):
            raise ValueError("invalid QK-owned Tart activation record")
        return name

    def standard_locations(self):
        return [("manual", self.home / "Applications" / EXECUTABLE), ("manual", Path("/Applications") / EXECUTABLE),
                ("manual", self.home / ".local/bin/tart"), ("manual", self.home / "bin/tart"),
                ("homebrew", Path("/opt/homebrew/opt/tart/libexec") / EXECUTABLE),
                ("homebrew", Path("/usr/local/opt/tart/libexec") / EXECUTABLE),
                ("homebrew", Path("/opt/homebrew/bin/tart")), ("manual", Path("/usr/local/bin/tart"))]

    def discover(self, settings, network):
        problems = []
        candidates = ([("configured", Path(settings["executable"]))] if "executable" in settings else
                      self.standard_locations())
        for origin, executable in candidates:
            if origin != "configured" and not executable.exists(): continue
            try:
                return probe(executable, origin, network), problems, None
            except (OSError, ValueError) as error:
                problems.append(f"{executable}: {error}")
        # An external installation is independent of Queuekeeper-owned software and its activation record.
        if "executable" in settings: return None, problems, None
        self.check_owned_paths()
        generation = self.generation()
        if generation:
            directory = self.root / "versions" / generation
            executable = directory / EXECUTABLE
            try:
                if directory.is_symlink(): raise ValueError("managed Tart generation must not be a symlink")
                validate_bundle(directory, RELEASE)
                found = probe(executable, "managed", network)
                if found["version"] != generation.split("-", 1)[0]:
                    raise ValueError("managed Tart generation has a different version")
                return found, problems, generation
            except (OSError, ValueError) as error:
                problems.append(f"{executable}: {error}")
        return None, problems, generation

    def plan(self, request):
        settings = self.settings()
        plan = {"version": VERSION, "parentId": request["parentId"], "profile": request["profile"],
                "network": request["network"], "installRequested": request["install"], "settings": settings}
        if not settings.get("enabled", True):
            return dict(plan, action="disabled", reason="Tart setup is disabled by the operator")
        facts = host_platform()
        plan["platform"] = facts
        if (not facts["appleSilicon"] or not facts["virtualization"] or
                not re.match(r"^\d+\.", facts["macOS"]) or int(facts["macOS"].split(".")[0]) < 13):
            return dict(plan, action="unavailable", reason="Tart needs Apple Silicon, virtualization and macOS 13 or newer")
        found, problems, generation = self.discover(settings, request["network"])
        plan.update(activeGeneration=generation, installation=found, problems=problems)
        if request["network"] == "outbound":
            helper = shutil.which("softnet")
            plan["networkHelper"] = {"required": "softnet", "found": helper,
                                     "reason": "outbound isolation needs separately approved Softnet"}
        if found:
            return dict(plan, action="use-existing")
        if not request["install"] or not settings.get("allowInstall", True) or "executable" in settings:
            return dict(plan, action="manual", reason="Install a compatible Tart yourself or configure its absolute path, then retry discovery")
        return dict(plan, action="install", release=RELEASE, destination=str(self.root / "versions"))

    def check_owned_paths(self):
        for path in (self.root, self.root / "versions", self.active):
            if path.is_symlink(): raise ValueError(f"managed Tart path must not be a symlink: {path}")

    @contextlib.contextmanager
    def locked(self, *, timeout=None):
        self.check_owned_paths()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.root / "setup.lock").open("a") as lock:
            if timeout is None:
                fcntl.flock(lock, fcntl.LOCK_EX)
            else:
                deadline = time.monotonic() + timeout
                while True:
                    try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB); break
                    except BlockingIOError:
                        if time.monotonic() >= deadline: raise TimeoutError("Tart setup lock timed out") from None
                        time.sleep(min(0.2, max(0, deadline - time.monotonic())))
            yield

    def apply(self, request):
        # Unavailable and discovery-only operations need not create software or a lock directory.
        before = self.plan(request)
        if plan_id(before) != request["planId"]:
            raise ValueError("Tart setup plan changed; review a new --plan")
        if before["action"] != "install":
            return before
        with self.locked():
            try:
                maintenance = json.loads((self.root.parent / "farm-restart.json").read_text())
            except FileNotFoundError:
                pass
            else:
                if (not isinstance(maintenance, dict) or maintenance.get("version") != 1
                        or not re.fullmatch(r"[0-9a-f]{32}", str(maintenance.get("id", "")))
                        or maintenance.get("state") not in ("complete", "cancelled")):
                    raise ValueError("this Mac has a pending farm restart")
            before = self.plan(request)
            if plan_id(before) != request["planId"]:
                raise ValueError("Tart setup plan changed; review a new --plan")
            self.install(before, request)
            return self.plan(request)

    def install(self, plan, request):
        versions = self.root / "versions"
        versions.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="stage-", dir=self.root) as work:
            directory = Path(work)
            archive, payload = directory / "tart.tar.gz", directory / "payload"
            payload.mkdir(mode=0o700)
            download(plan["release"], archive)
            # Verify again at the extraction boundary, even if the downloader was replaced.
            if digest(archive) != plan["release"]["sha256"]: raise ValueError("Tart archive SHA-256 mismatch")
            extract(archive, payload)
            validate_bundle(payload, plan["release"])
            found = probe(payload / EXECUTABLE, "managed", plan["network"])
            if found["version"] != plan["release"]["version"]:
                raise ValueError("Tart archive does not contain the reviewed version")
            if plan_id(self.plan(request)) != request["planId"]:
                raise ValueError("Tart setup plan changed during staging; review a new --plan")
            name = plan["release"]["version"] + "-" + directory.name
            installed = versions / name
            payload.rename(installed)
            # Verify at the final path before making it active. The old pointer is intact until replace.
            try:
                validate_bundle(installed, plan["release"])
                final = probe(installed / EXECUTABLE, "managed", plan["network"])
                if final["sha256"] != found["sha256"] or final["version"] != found["version"]:
                    raise ValueError("Tart executable changed after staging")
                if plan_id(self.plan(request)) != request["planId"]:
                    raise ValueError("Tart setup plan changed before activation; review a new --plan")
                activation = directory / "active.json"
                with activation.open("x") as stream:
                    json.dump(name, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(activation, self.active)
            except BaseException:
                # If the atomic replace succeeded just before interruption, keep its target.
                if self.generation() != name: shutil.rmtree(installed)
                raise


def answer(request):
    if any(os.environ.get(marker) for marker in OPERATOR_MARKERS):
        raise ValueError("only the operator can set up Tart, outside a project run")
    if (not isinstance(request, dict) or set(request) != {"version", "parentId", "profile", "network", "install", "planId"} or
            type(request["version"]) is not int or request["version"] != VERSION or
            not isinstance(request["profile"], str) or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", request["profile"]) or
            len(request["profile"]) > 63 or request["network"] not in ("none", "outbound") or
            type(request["install"]) is not bool or (request["planId"] is not None and
            (not isinstance(request["planId"], str) or not re.fullmatch(r"[0-9a-f]{64}", request["planId"])))):
        raise ValueError("invalid Tart setup request")
    if not request["parentId"] or request["parentId"] != hardware_id():
        raise ValueError("this Mac did not confirm the requested hardware UUID")
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    directory = Path(os.environ.get("HEAVY_SLOT_DIR") or home / "Library/Application Support/queuekeeper")
    tart = Tart(directory, home)
    plan = tart.apply(request) if request["planId"] else tart.plan(request)
    return dict(plan, planId=plan_id(plan))


if __name__ == "__main__":
    try:
        print(json.dumps(answer(json.loads(sys.argv[1]))))
    except (OSError, ValueError, tarfile.TarError) as error:
        print(json.dumps({"error": str(error)}))
