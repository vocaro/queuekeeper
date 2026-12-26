"""Cargo's runner for Android programs: `cargo_runner.py SOCKET TARGET PROGRAM [ARGUMENT ...]` runs PROGRAM on the
emulator that the `qk android cargo` listening at SOCKET took (cargo.py), and ends with the program's status.

Cargo starts it by its path for each program, so it imports the standard library alone.
"""
import contextlib
from multiprocessing.connection import Client
import os
from pathlib import Path
import shlex
import subprocess
import sys

COPY_TIMEOUT = 600
TIMEOUT = 60


class Failed(RuntimeError):
    """The emulator or adb failed, not the program."""


def ask(address, **request):
    with Client(address, "AF_UNIX") as command:
        command.send(request)
        return command.recv()


def adb(device, *words, timeout=TIMEOUT):
    command = [device["adb"], "-s", device["serial"], *words]
    try: done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                               timeout=timeout)
    except (OSError, subprocess.SubprocessError) as error: raise Failed(f"adb {words[0]}: {error}") from None
    if done.returncode:
        raise Failed(f"adb {words[0]} exited {done.returncode}: {(done.stderr or done.stdout).strip()[-500:]}")
    return done.stdout


def run(device, program, arguments):
    """The status that program ends with on device. adb's own can be the program's or adb's: it exits 255 when the
    emulator stops during a program, and 1 when there is none (platform-tools 37.0.3, 2026-12-26). So the shell there
    writes the status down, and one that cannot be read is a failure of the emulator."""
    folder = f"{device['folder']}/programs/{os.getpid()}"
    adb(device, "shell", f"mkdir -p {folder}/tmp")
    try:
        adb(device, "push", program, f"{folder}/", timeout=COPY_TIMEOUT)
        given = {"TMPDIR": f"{folder}/tmp", **device["environment"]}
        words = ["env", *(f"{name}={value}" for name, value in given.items()), f"{folder}/{Path(program).name}",
                 *arguments]
        ended = subprocess.run([device["adb"], "-s", device["serial"], "shell",
                                f"cd {shlex.quote(device['directory'])} && {shlex.join(words)}; "
                                f"status=$?; echo $status > {folder}/status; exit $status"]).returncode
        status = adb(device, "shell", f"cat {folder}/status").strip()
        if not status.isdecimal(): raise Failed(f"{Path(program).name} left no status; adb exited {ended}")
        return int(status)
    finally:
        # The next holder starts from the pool's template: this keeps the emulator's disk free for the next program.
        try: adb(device, "shell", f"rm -rf {folder}")
        except Failed: pass


def main(address, target, program, *arguments):
    try:
        device = ask(address, target=target, directory=os.getcwd(), environment=dict(os.environ))
        if "error" in device:
            print(f"qk android cargo: {Path(program).name} did not run: {device['error']}", file=sys.stderr)
            return 1
        try: status = run(device, program, arguments)
        except Failed as error:
            print(f"qk android cargo: {Path(program).name}: {error}", file=sys.stderr)
            # A command that is already ending needs no reason.
            with contextlib.suppress(OSError, EOFError): ask(address, failure=f"{Path(program).name}: {error}")
            return 1
        ask(address, status=status)
        return status
    except (OSError, EOFError) as error:
        print(f"qk android cargo: {Path(program).name} did not run: its command does not answer: {error}",
              file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
