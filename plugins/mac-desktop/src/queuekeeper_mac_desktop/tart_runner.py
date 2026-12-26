"""Build and identify the optional standalone Tart CLI guest runner.

This command is an explicit operator build. It never contacts Tart or a guest.
"""
import argparse
import hashlib
import json
from pathlib import Path
import os
import plistlib
import stat
import subprocess
import sys
import tempfile

RUNNER_VERSION = "qk-cli-8"
PACKAGED_RUNNER_VERSIONS = ("qk-cli-3", "qk-cli-4", "qk-cli-5", "qk-cli-6", "qk-cli-7", RUNNER_VERSION)
RETIRED_RUNNER_VERSIONS = ("qk-cli-1", "qk-cli-2")
QUALIFICATION_LIMIT = "guest-wide account, signing-key, privacy and console facts remain unobservable through supported standard-login interfaces"
GUEST_PATH = "/Users/qk-test/.qk-guest"
# macOS ships an older /usr/bin/python3 shim. Prefer approved installed guest
# interpreters over it, using the same fixed search path for probe and execution.
GUEST_PYTHON = ("/usr/bin/env", "-i", "PATH=/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin", "python3", "-I")
MAX_BYTES = 16 * 1024 * 1024
SOURCE = Path(__file__).with_name("guest_runner") / "main.swift"
CONSOLE_SOURCE = SOURCE.with_name("console.swift")
KEYCHAIN_DETAIL_SOURCE = SOURCE.with_name("keychain_detail.swift")
# macOS refuses Apple events from a hardened program without asking anyone,
# unless it is signed with this entitlement and says what it wants them for.
ENTITLEMENTS = {"com.apple.security.automation.apple-events": True}
INFORMATION = {"CFBundleIdentifier": "org.queuekeeper.guest-runner", "CFBundleName": "Queuekeeper guest runner",
               "NSAppleEventsUsageDescription": "Queuekeeper checks the app that a test in this VM drives."}
FAILURES = frozenset({
    "use the dedicated standard qk-test login",
    "guest-wide personal accounts, data-protection keys and privacy grants cannot be verified through supported standard-login interfaces; inspect baseline-diagnostics",
    "guest-wide reusable signing keys are unobservable through the available keychain access groups",
    "guest-wide privacy grants are not observable through supported process-scoped interfaces",
    "the primary console observation cannot establish absence of other console sessions",
    "remove guest filesystem shares and resolve unknown mounts",
    "fresh-provisioning scoped observations did not meet the CLI contract",
    "disconnect the guest network and remove non-link-local guest addresses",
})


def refusal(stderr):
    message = stderr.decode(errors="replace").strip() if isinstance(stderr, bytes) else stderr.strip()
    prefix = "guest baseline: "
    if message.startswith(prefix) and message[len(prefix):] in FAILURES:
        return message
    return "guest baseline probe did not confirm permissions"


def diagnostic(raw, *, version=RUNNER_VERSION):
    """Only these fixed, scoped observations can appear in an operator result."""
    fields = {"testIdentity", "visibleFileKeysEmpty", "localMounts", "noRoutableAddresses", "transportParent"}
    unknown = {"guestWidePersonalAccounts", "guestWideSigningKeys", "guestWidePrivacyGrants", "allConsoleSessions"}
    try:
        value = json.loads(raw)
        if (not isinstance(value, dict)
                or set(value) != fields | unknown | {"runnerVersion", "diagnosticProtocol", "primaryConsole"}
                or value["runnerVersion"] != version or type(value["diagnosticProtocol"]) is not int
                or value["diagnosticProtocol"] != 1
                or any(value[field] not in ("confirmed", "refused", "unknown") for field in fields)
                or any(value[field] != "unknown" for field in unknown)
                or value["primaryConsole"] not in ("loginwindow", "user-present", "test-user-present", "unknown")):
            raise ValueError()
        return value
    except (TypeError, ValueError):
        raise ValueError("guest diagnostic response is unavailable or incompatible") from None


def fresh_probe(raw, *, desktop=False, version=RUNNER_VERSION, system_keychain=False):
    try:
        value = json.loads(raw)
        if not isinstance(value, dict) or value.pop("mode", None) != "fresh-provisioning":
            raise ValueError()
        categories = value.pop("fileKeychains", None)
        digest = value.pop("keychainDiagnosticSha256", None)
        if system_keychain:
            if (desktop or digest != keychain_diagnostic_digest() or not isinstance(categories, dict)
                    or set(categories) != {"system", "testLogin", "other"}
                    or categories["system"] not in ("private-key-present", "no-visible-private-key")
                    or any(categories[key] not in ("no-visible-private-key", "not-listed")
                           for key in ("testLogin", "other"))):
                raise ValueError()
        elif categories is not None or digest is not None:
            raise ValueError()
        observed = diagnostic(json.dumps(value), version=version)
        if (any(observed[key] != "confirmed" for key in
                ("testIdentity", "localMounts", "noRoutableAddresses", "transportParent"))
                # macOS gives a desktop login private keys of its own. Its service looks for signing identities.
                or (observed["visibleFileKeysEmpty"] == "refused" and not desktop and
                    (not system_keychain or categories["system"] != "private-key-present"))
                or observed["primaryConsole"] == "user-present"
                or (not desktop and observed["primaryConsole"] == "test-user-present")):
            raise ValueError()
        if system_keychain:
            observed.update(fileKeychains=categories, keychainDiagnosticSha256=digest)
        return observed
    except (TypeError, ValueError):
        raise ValueError("fresh-provisioning scoped observations did not meet the CLI contract") from None


# These optional troubleshooting queries run through the existing verified
# standard-login guest channel only after an isolation refusal. Their output is
# bounded categorical counts, never mount locations, names or addresses.
REFUSAL_DETAIL = r"""
import collections, ipaddress, json, subprocess, sys

counts = collections.Counter()
if sys.argv[1] == "mounts":
    types = {"apfs", "devfs", "autofs", "tmpfs", "lifs", "hfs", "nfs", "smbfs", "virtiofs",
             "exfat", "msdos", "webdav", "fusefs", "afpfs", "udf"}
    raw = subprocess.check_output(["/sbin/mount"], text=True, timeout=5)
    for line in raw.splitlines():
        _, separator, tail = line.rpartition(" (")
        if not separator or not tail.endswith(")"):
            counts["unparsed"] += 1
            continue
        flags = tail[:-1].split(", ")
        kind = flags[0] if flags[0] in types else "other"
        counts[kind + (".local" if "local" in flags[1:] else ".local-not-reported")] += 1
elif sys.argv[1] == "addresses":
    raw = subprocess.check_output(["/sbin/ifconfig", "-a"], text=True, timeout=5)
    for line in raw.splitlines():
        words = line.split()
        if not words or words[0] not in ("inet", "inet6"):
            continue
        try:
            address = ipaddress.ip_address(words[1].split("%")[0])
        except (ValueError, IndexError):
            counts["unparsed"] += 1
            continue
        kind = "loopback" if address.is_loopback else "link-local" if address.is_link_local else "other"
        counts[f"v{address.version}.{kind}"] += 1
else:
    raise ValueError("unsupported diagnostic")
print(json.dumps(dict(counts)))
"""
MOUNT_TYPES = ("apfs", "devfs", "autofs", "tmpfs", "lifs", "hfs", "nfs", "smbfs", "virtiofs",
               "exfat", "msdos", "webdav", "fusefs", "afpfs", "udf", "other")


KEYCHAIN_DETAIL = r"""
import json, pathlib, subprocess, sys, tempfile

def fail(phase):
    print(json.dumps({"failure": phase}))
    raise SystemExit(0)

try:
    with tempfile.TemporaryDirectory(prefix="qk-keychain-detail-") as temporary:
        directory = pathlib.Path(temporary)
        source, binary = directory / "detail.swift", directory / "detail"
        developer = pathlib.Path(sys.argv[2]) / "Contents/Developer"
        compiler = developer / "Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc"
        sdk = developer / "Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk"
        if not sdk.is_dir() or not compiler.is_file():
            fail("sdk-unavailable")
        source.write_text(sys.argv[1])
        cache = directory / "module-cache"
        cache.mkdir()
        # The RPC Python starts with env -i. Give the compiler a private
        # home, SDK, temporary directory and module cache, never the user's.
        environment = {"PATH": "/usr/bin:/bin", "HOME": temporary, "TMPDIR": temporary,
                       "DEVELOPER_DIR": str(developer), "SDKROOT": str(sdk)}
        try:
            built = subprocess.run([str(compiler), "-sdk", str(sdk), "-module-cache-path", str(cache),
                                    str(source), "-o", str(binary)],
                                   env=environment, capture_output=True, timeout=120)
            if built.returncode:
                fail("compile-failed")
        except subprocess.TimeoutExpired:
            fail("compile-timeout")
        except OSError:
            fail("compile-unavailable")
        # Match the reviewed RPC daemon's runtime HOME and search path.
        # The private compiler HOME must not change the guest keychain list.
        runtime = {"HOME": "/Users/qk-test", "PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin"}
        try:
            result = subprocess.run([str(binary)], env=runtime, capture_output=True, timeout=15)
            if result.returncode:
                fail("run-failed")
        except subprocess.TimeoutExpired:
            fail("run-timeout")
        except OSError:
            fail("run-unavailable")
        try:
            value = json.loads(result.stdout)
            if (not isinstance(value, dict) or set(value) != {"testLogin", "system", "other"}
                    or not all(status in ("private-key-present", "no-visible-private-key", "unavailable", "not-listed")
                               for status in value.values())):
                fail("decode-failed")
        except (ValueError, TypeError):
            fail("decode-failed")
        print(json.dumps(value))
except (OSError, ValueError):
    fail("scratch-unavailable")
"""

KEYCHAIN_FAILURES = {"sdk-unavailable", "compile-failed", "compile-timeout", "compile-unavailable",
                     "run-failed", "run-timeout", "run-unavailable", "decode-failed", "scratch-unavailable"}


def keychain_diagnostic_digest(source=None):
    if source is None:
        source = KEYCHAIN_DETAIL_SOURCE.read_bytes()
    return hashlib.sha256(KEYCHAIN_DETAIL.encode() + b"\0" + source).hexdigest()


def refusal_keychains(guest, python, xcode, expected):
    try:
        source = KEYCHAIN_DETAIL_SOURCE.read_bytes()
        if keychain_diagnostic_digest(source) != expected:
            return None, "plan-mismatch"
        raw = guest(*python, "-c", KEYCHAIN_DETAIL, source.decode(), xcode, timeout=165)
    except (OSError, ValueError, TypeError):
        return None, "transport-failed"
    try:
        value = json.loads(raw)
        if isinstance(value, dict):
            if set(value) == {"failure"} and value["failure"] in KEYCHAIN_FAILURES:
                return None, value["failure"]
            if (set(value) == {"testLogin", "system", "other"}
                    and all(status in ("private-key-present", "no-visible-private-key", "unavailable", "not-listed")
                            for status in value.values())):
                return value, None
    except (ValueError, TypeError):
        pass
    return None, "decode-failed"


def refusal_details(guest, python, observations):
    details = {}
    categories = {
        "mounts": (observations["localMounts"], {kind + "." + locality for kind in MOUNT_TYPES
                   for locality in ("local", "local-not-reported")}),
        "addresses": (observations["noRoutableAddresses"], {f"v{family}.{kind}" for family in (4, 6)
                      for kind in ("loopback", "link-local", "other")}),
    }
    for name, (status, keys) in categories.items():
        if status == "confirmed":
            continue
        try:
            value = json.loads(guest(*python, "-c", REFUSAL_DETAIL, name))
            if (isinstance(value, dict) and set(value) <= keys | {"unparsed"}
                    and all(type(count) is int and 0 < count <= 4096 for count in value.values())):
                details[name] = value
        except (ValueError, TypeError):
            pass
    return details


def read_fresh(read, recipe, *, keychain_digest=None):
    # A desktop-capable candidate may have the dedicated user on its console.
    # This scoped reading never qualifies the desktop. The parent separately
    # exercises the guarded service, capture and application protocol.
    desktop = "desktop" in recipe
    if recipe["contract"].get("systemKeychain"):
        observed = diagnostic(read(recipe["runnerPath"], "baseline-diagnostics"), version=recipe["runnerVersion"])
        digest = keychain_digest or keychain_diagnostic_digest()
        categories, failure = refusal_keychains(read, GUEST_PYTHON, recipe["xcodePath"], digest)
        if failure:
            raise ValueError("System keychain classification unavailable: " + failure)
        return fresh_probe(json.dumps(dict(observed, mode="fresh-provisioning",
                                           fileKeychains=categories, keychainDiagnosticSha256=digest)),
                           version=recipe["runnerVersion"], system_keychain=True)
    args = [recipe["runnerPath"], "baseline-probe", "fresh-provisioning"]
    if desktop:
        args.append("desktop")
    return fresh_probe(read(*args), desktop=desktop, version=recipe["runnerVersion"])


def system_dependencies(output):
    """Only dependencies resolved by macOS itself, with no external library search path."""
    lines = output.splitlines()
    if len(lines) < 2 or not lines[0].endswith(":"):
        return False
    return all(
        line.strip().startswith(("/usr/lib/", "/System/Library/Frameworks/"))
        and " (compatibility version " in line
        for line in lines[1:]
    )


def check_executable(read, path):
    if not system_dependencies(read("/usr/bin/otool", "-L", path)):
        raise ValueError("guest runner has unknown or external executable dependencies")
    read("/usr/bin/codesign", "--verify", "--strict", path)


def artifact_bytes(path):
    """Reject links, shared files, mutable artifacts and oversized input."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_uid != os.getuid()
                or before.st_mode & 0o022 or not 0 < before.st_size <= MAX_BYTES):
            raise ValueError("guest runner artifact is not a private regular executable")
        data = stream.read(MAX_BYTES + 1)
        after = os.fstat(stream.fileno())
        if (len(data) != before.st_size or (before.st_mtime_ns, before.st_ctime_ns) !=
                (after.st_mtime_ns, after.st_ctime_ns)):
            raise ValueError("guest runner artifact changed while being read")
    return data


def build(output):
    if output.name != RUNNER_VERSION or output.exists() or output.is_symlink():
        raise ValueError("choose a new output file named " + RUNNER_VERSION)
    if not output.parent.is_dir() or output.parent.is_symlink():
        raise ValueError("create the private artifact directory before building")
    with tempfile.TemporaryDirectory(prefix="qk-runner-", dir=output.parent) as directory:
        artifact = Path(directory) / RUNNER_VERSION
        information, entitlements = Path(directory) / "Info.plist", Path(directory) / "entitlements.plist"
        information.write_bytes(plistlib.dumps(INFORMATION))
        entitlements.write_bytes(plistlib.dumps(ENTITLEMENTS))
        subprocess.run(["/usr/bin/swiftc", "-O", "-target", "arm64-apple-macos13.0",
                        str(SOURCE), str(CONSOLE_SOURCE), "-o", str(artifact), "-Xlinker", "-sectcreate",
                        "-Xlinker", "__TEXT", "-Xlinker", "__info_plist", "-Xlinker", str(information)], check=True)
        # A hardened copy of this executable also runs inside the guest's
        # console domain. Ad-hoc signing uses no operator credential.
        subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--options", "runtime",
                        "--entitlements", str(entitlements), str(artifact)], check=True)
        def read(*args):
            return subprocess.run(args, check=True, capture_output=True, text=True, timeout=30).stdout
        check_executable(read, str(artifact))
        digest = hashlib.sha256(artifact_bytes(artifact)).hexdigest()
        os.link(artifact, output)
    return digest


def recipe(digest, args):
    value = {
        "contract": {"version": 1, "os": args.os, "toolchain": args.toolchain, "runnerProtocol": 1,
                     "network": "none", "gui": False},
        "capacity": args.capacity, "osBuild": args.os_build, "xcodeBuild": args.xcode_build,
        "xcodePath": args.xcode_path, "runnerPath": GUEST_PATH, "runnerSha256": digest,
        "runnerVersion": RUNNER_VERSION, "accountState": "pre-consent", "guiGrants": [],
        "template": args.template, "ipsw": None,
    }
    if getattr(args, "mode", "strict") == "fresh-provisioning":
        import re
        if not args.ipsw or not Path(args.ipsw).is_absolute() or not re.fullmatch(r"[0-9a-f]{64}", args.ipsw_sha256 or ""):
            raise ValueError("fresh-provisioning requires an approved local IPSW and digest")
        value["contract"]["mode"] = "fresh-provisioning"
        value.update(accountState="unknown", guiGrants=None,
                     ipsw={"path": args.ipsw, "sha256": args.ipsw_sha256})
    if getattr(args, "system_keychain", None):
        if getattr(args, "mode", "strict") != "fresh-provisioning":
            raise ValueError("System keychain records require fresh-provisioning mode")
        value["contract"]["systemKeychain"] = args.system_keychain
    if getattr(args, "first_boot", "attended") == "provisioned":
        if getattr(args, "mode", "strict") != "fresh-provisioning":
            raise ValueError("provisioned first boot needs fresh-provisioning mode")
        value["firstBoot"] = "provisioned"
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--os", required=True)
    parser.add_argument("--os-build", required=True)
    parser.add_argument("--toolchain", required=True)
    parser.add_argument("--xcode-build", required=True)
    parser.add_argument("--xcode-path", default="/Applications/Xcode.app")
    parser.add_argument("--capacity", type=int, default=1)
    parser.add_argument("--template")
    parser.add_argument("--mode", choices=("strict", "fresh-provisioning"), default="strict")
    parser.add_argument("--system-keychain", choices=("allow-system-records",),
                        help="explicitly allow scoped System keychain records for disconnected fresh CLI profiles")
    parser.add_argument("--first-boot", choices=("attended", "provisioned"), default="attended")
    parser.add_argument("--ipsw")
    parser.add_argument("--ipsw-sha256")
    parser.add_argument("--existing", action="store_true", help="generate a recipe from an already built private artifact")
    args = parser.parse_args()
    try:
        if args.existing:
            digest = hashlib.sha256(artifact_bytes(args.output)).hexdigest()
        else:
            digest = build(args.output)
        print(json.dumps(recipe(digest, args), indent=2))
    except (OSError, ValueError, subprocess.SubprocessError):
        print("guest runner build or artifact verification failed", file=sys.stderr)
        return 2
    return 0


# Sent through the managed candidate's guest-agent socket. It accepts only the
# artifact's bytes and digest; no filename, credentials or executable command.
STAGE = r'''
import hashlib
import os
import stat
import sys
import tempfile

def verify(stream, *digests):
    info = os.fstat(stream.fileno())
    found = hashlib.sha256(stream.read(16 * 1024 * 1024 + 1)).hexdigest()
    return found if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                     and info.st_mode & 0o777 == 0o700 and found in digests) else None

def stage():
    digest, *earlier = sys.argv[1:]
    data = sys.stdin.buffer.read(16 * 1024 * 1024 + 1)
    if len(data) > 16 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError()
    root = os.open("/Users/qk-test", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(root)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError()
        name = ".qk-guest"
        replacing = False
        try:
            with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=root), "rb") as existing:
                found = verify(existing, digest, *earlier)
                if not found:
                    raise ValueError()
                if found == digest:
                    return
                replacing = True
        except FileNotFoundError:
            pass
        # An exclusive private temporary file and an exclusive link publish the
        # bytes atomically. Replace only the reviewed earlier artifact.
        fd, temporary = tempfile.mkstemp(prefix=".qk-stage-", dir="/Users/qk-test")
        try:
            with os.fdopen(fd, "wb") as output:
                os.fchmod(output.fileno(), 0o700)
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            if replacing:
                os.replace(os.path.basename(temporary), name, src_dir_fd=root, dst_dir_fd=root)
            else:
                os.link(os.path.basename(temporary), name, src_dir_fd=root, dst_dir_fd=root)
            os.fsync(root)
        finally:
            try:
                os.unlink(os.path.basename(temporary), dir_fd=root)
            except FileNotFoundError:
                pass
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=root), "rb") as installed:
            if not verify(installed, digest):
                raise ValueError()
    finally:
        os.close(root)

try:
    stage()
    print("installed")
except (OSError, ValueError):
    sys.exit(2)
'''


if __name__ == "__main__":
    sys.exit(main())
