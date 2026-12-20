"""Build the optional instrumented guest picker app without installing or launching it."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile

from . import tart_runner

PICKER_VERSION = "qk-picker-2"
PICKER_VERSIONS = ("qk-picker-1", PICKER_VERSION)
BUNDLE = "org.queuekeeper.guest-picker"
APP_NAME = "qk-picker.app"
SOURCE = tart_runner.SOURCE.with_name("picker.swift")
GUEST_PATH = "/Users/qk-test/.qk-picker/" + APP_NAME
FILES = {"Contents/Info.plist", "Contents/MacOS/qk-picker", "Contents/_CodeSignature/CodeResources"}


def approved(value):
    if (not isinstance(value, dict) or set(value) != {"path", "manifest"}
            or not isinstance(value["path"], str) or not Path(value["path"]).is_absolute()
            or Path(value["path"]).name != APP_NAME):
        raise ValueError("picker needs a private approved bundle path and manifest")
    identity = value["manifest"]
    if (not isinstance(identity, dict) or set(identity) != {"version", "bundle", "files"}
            or identity["version"] not in PICKER_VERSIONS or identity["bundle"] != BUNDLE
            or not isinstance(identity["files"], dict) or set(identity["files"]) != FILES
            or any(not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                   for digest in identity["files"].values())):
        raise ValueError("picker bundle manifest is invalid")
    return identity


def payload(value):
    identity = approved(value)
    app = Path(value["path"])
    if manifest(app) != identity:
        raise ValueError("picker bundle differs from its approved manifest")
    try:
        subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(app)],
                       check=True, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("approved picker code signature did not verify") from None
    files = {}
    for name, digest in identity["files"].items():
        data = tart_runner.artifact_bytes(app / name)
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("picker bundle changed during delivery")
        files[name] = base64.b64encode(data).decode("ascii")
    return json.dumps({"manifest": identity, "data": files}).encode("ascii")


def verify_guest(read, value, python):
    identity = approved(value)
    if read(*python, "-c", VERIFY, json.dumps(identity)) != "verified":
        raise ValueError("guest picker bundle does not match its approved manifest")
    read("/usr/bin/codesign", "--verify", "--strict", GUEST_PATH)
    tart_runner.check_executable(read, GUEST_PATH + "/Contents/MacOS/qk-picker")



def manifest(app):
    """Bind the complete regular signed bundle, including the Info.plist and signature."""
    info = app.lstat()
    if (app.name != APP_NAME or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o022):
        raise ValueError("picker bundle is not private")
    files = {}
    for path in sorted(app.rglob("*")):
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022:
            continue
        files[str(path.relative_to(app))] = hashlib.sha256(tart_runner.artifact_bytes(path)).hexdigest()
    if set(files) != FILES:
        raise ValueError("picker bundle is incomplete")
    version = plistlib.loads(tart_runner.artifact_bytes(app / "Contents/Info.plist")).get("CFBundleVersion")
    if version not in {"1", "2"}:
        raise ValueError("unsupported picker bundle version")
    return {"version": "qk-picker-" + version, "bundle": BUNDLE, "files": files}


def build(output):
    parent = output.parent.lstat()
    if (output.name != APP_NAME or not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != os.getuid() or parent.st_mode & 0o077):
        raise ValueError("choose a new picker app in a private artifact directory")
    output.mkdir(mode=0o700)
    try:
        contents = output / "Contents"
        executable = contents / "MacOS" / "qk-picker"
        executable.parent.mkdir(parents=True, mode=0o700)
        (contents / "Info.plist").write_bytes(plistlib.dumps({
            "CFBundleExecutable": "qk-picker", "CFBundleIdentifier": BUNDLE,
            "CFBundleName": "Queuekeeper Picker", "CFBundlePackageType": "APPL",
            "CFBundleShortVersionString": "2.0", "CFBundleVersion": "2",
            "LSMinimumSystemVersion": "13.0",
        }))
        with tempfile.TemporaryDirectory(prefix="qk-picker-source-") as source:
            main = Path(source) / "main.swift"
            main.write_text(tart_runner.SOURCE.read_text() + "\nMainActor.assumeIsolated { PickerFixtureApp.main() }\n")
            subprocess.run(["/usr/bin/swiftc", "-O", "-D", "QK_PICKER_BUILD",
                            "-target", "arm64-apple-macos13.0", str(main), str(SOURCE),
                            "-o", str(executable)], check=True)
        # Ad-hoc identity only, no signing credentials or installation. The
        # independent operator approval must bind the resulting bundle manifest.
        subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--options", "runtime",
                        str(output)], check=True)
        subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(output)], check=True)

        def read(*args):
            return subprocess.run(args, check=True, capture_output=True, text=True, timeout=30).stdout

        tart_runner.check_executable(read, str(executable))
        return manifest(output)
    except (OSError, ValueError, subprocess.SubprocessError):
        shutil.rmtree(output)
        raise


# The fixed stage path and exact file set contain no paths supplied by the
# project or by the guest. The parent approves these bytes before boot.
# A partially installed bundle refuses verification and cannot qualify.
_GUEST = r'''import base64
import hashlib
import json
import os
from pathlib import Path
import stat
import sys

HOME = Path("/Users/qk-test")
ROOT = HOME / ".qk-picker"
APP = ROOT / "qk-picker.app"
LIMIT = 16 * 1024 * 1024
FILES = {"Contents/Info.plist": 0o600, "Contents/MacOS/qk-picker": 0o700,
         "Contents/_CodeSignature/CodeResources": 0o600}
DIRS = {"Contents", "Contents/MacOS", "Contents/_CodeSignature"}

def directory(path, *, private=True):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & (0o077 if private else 0o022)):
        raise ValueError()

def expected(manifest):
    if (set(manifest) != {"version", "bundle", "files"} or manifest["version"] not in ("qk-picker-1", "qk-picker-2")
            or manifest["bundle"] != "org.queuekeeper.guest-picker" or set(manifest["files"]) != set(FILES)):
        raise ValueError()
    return manifest["files"]

def verify(manifest):
    directory(HOME, private=False)
    directory(ROOT)
    directory(APP)
    hashes = expected(manifest)
    found = set()
    for path in APP.rglob("*"):
        name = str(path.relative_to(APP))
        if name in DIRS:
            directory(path)
            found.add(name)
        elif name in FILES:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                        or stat.S_IMODE(info.st_mode) != FILES[name] or not 0 < info.st_size <= LIMIT
                        or hashlib.sha256(stream.read(LIMIT + 1)).hexdigest() != hashes[name]):
                    raise ValueError()
            found.add(name)
        else:
            raise ValueError()
    if found != set(FILES) | DIRS:
        raise ValueError()

def stage(message):
    manifest, data = message["manifest"], message["data"]
    hashes = expected(manifest)
    if set(data) != set(FILES):
        raise ValueError()
    contents = {}
    for name, digest in hashes.items():
        blob = base64.b64decode(data[name], validate=True)
        if not 0 < len(blob) <= LIMIT or hashlib.sha256(blob).hexdigest() != digest:
            raise ValueError()
        contents[name] = blob
    directory(HOME, private=False)
    ROOT.mkdir(mode=0o700, exist_ok=True)
    directory(ROOT)
    try:
        APP.mkdir(mode=0o700)
    except FileExistsError:
        verify(manifest)
        return
    for name in sorted(DIRS):
        (APP / name).mkdir(mode=0o700)
    for name, blob in contents.items():
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(APP / name, flags, FILES[name]), "wb") as stream:
            os.fchmod(stream.fileno(), FILES[name])
            stream.write(blob)
            stream.flush()
            os.fsync(stream.fileno())
    verify(manifest)
'''

STAGE = _GUEST + r'''
try:
    limit = (LIMIT * 4 // 3 + 4) * len(FILES) + 65536
    raw = sys.stdin.buffer.read(limit + 1)
    if len(raw) > limit:
        raise ValueError()
    stage(json.loads(raw))
    print("installed")
except (OSError, TypeError, KeyError, ValueError):
    sys.exit(2)
'''

VERIFY = _GUEST + r'''
try:
    verify(json.loads(sys.argv[1]))
    print("verified")
except (OSError, TypeError, KeyError, ValueError):
    sys.exit(2)
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(build(args.output), indent=2, sort_keys=True))
    except (OSError, ValueError, subprocess.SubprocessError):
        print("guest picker artifact build or verification failed", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
