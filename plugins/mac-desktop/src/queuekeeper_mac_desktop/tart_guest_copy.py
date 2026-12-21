"""Explicit, offline build of the optional attended guest text-copy companion."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile

DIRECTORY = Path(__file__).with_name("guest_first_boot")
WIRE = DIRECTORY / "copy_wire.swift"
GUEST = DIRECTORY / "copy_guest.swift"
NAME = "qk-guest-copy"
MAX_BYTES = 16 * 1024 * 1024


def source_digest():
    return hashlib.sha256(GUEST.read_bytes() + b"\0" + WIRE.read_bytes()).hexdigest()


def verify_executable(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022
            or not info.st_mode & 0o111 or not 0 < info.st_size <= MAX_BYTES):
        raise ValueError("copy companion is not a private regular executable")
    result = subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(path)], capture_output=True, timeout=30)
    if result.returncode:
        raise ValueError("copy companion signature could not be verified")


def build(output):
    if output.name != NAME or output.exists() or output.is_symlink():
        raise ValueError("choose a new private output file named " + NAME)
    if not output.parent.is_dir() or output.parent.is_symlink():
        raise ValueError("create the private artifact directory before building")
    guest, wire = GUEST.read_bytes(), WIRE.read_bytes()
    source = hashlib.sha256(guest + b"\0" + wire).hexdigest()
    with tempfile.TemporaryDirectory(prefix="qk-copy-", dir=output.parent) as directory:
        binary = Path(directory) / NAME
        guest_source = binary.with_name(GUEST.name)
        wire_source = binary.with_name(WIRE.name)
        guest_source.write_bytes(guest)
        wire_source.write_bytes(wire)
        subprocess.run(["/usr/bin/swiftc", "-O", "-parse-as-library", "-target", "arm64-apple-macos27.0",
                        str(guest_source), str(wire_source), "-o", str(binary)], check=True)
        subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(binary)], check=True)
        verify_executable(binary)
        if source_digest() != source:
            raise ValueError("copy companion source changed during its build")
        digest = hashlib.sha256(binary.read_bytes()).hexdigest()
        os.link(binary, output)
    return {"path": str(output), "sha256": digest, "sourceSha256": source}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(json.dumps(build(args.output.absolute()), indent=2))
