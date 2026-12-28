"""Run Cargo with the Android NDK's compilers, and what it builds, such as tests, on an emulator of the project's pool:
`qk android cargo test --manifest-path src/Cargo.toml`.

Everything from the first word that is not one of the options below goes to Cargo as it is. The NDK, its API level and
what the programs need on the emulator come from queuekeeper.json's android.cargo. The target is aarch64-linux-android
unless --target or CARGO_BUILD_TARGET names another.

The emulator is taken for the first program Cargo runs, after it built them all, so `build` and `test --no-run` take
none, and is released when Cargo ends. Cargo's status is returned, or 3 (unmeasured) when there is no NDK or when an
emulator or adb, and not a program, failed.

How it works: Cargo starts cargo_runner.py for each program (CARGO_TARGET_*_RUNNER), which asks this process, by a
socket, for the emulator. This process takes it and holds it, since a reservation counts only while the process that
made it runs, and answers one runner at a time, since rustdoc starts several at once.
"""
import argparse
import contextlib
import fnmatch
import json
from multiprocessing.connection import Client, Listener
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import tomllib

from queuekeeper import lane_results, processes
from queuekeeper.lane_record import RESULTS_VARIABLE
from queuekeeper_mobile import devices as device_record
from . import adb, cargo_runner, sdk, settings
from .emulator_tests import emulator_processes
from .emulators import pool as emulator_pool

# Each Rust target for Android: the prefix of the NDK's compiler for it, and the ABI a device that runs it lists.
TARGETS = {"aarch64-linux-android": ("aarch64-linux-android", "arm64-v8a"),
           "armv7-linux-androideabi": ("armv7a-linux-androideabi", "armeabi-v7a"),
           "i686-linux-android": ("i686-linux-android", "x86"),
           "x86_64-linux-android": ("x86_64-linux-android", "x86_64")}
TARGET = "aarch64-linux-android"
# Where rustup's own installer and Homebrew keep rustup's cargo and rustc. Homebrew leaves its rustup's off the PATH,
# where its other Rust is, which has no target but this Mac's and reads no rust-toolchain.toml.
RUSTUP = ("~/.cargo/bin", "/opt/homebrew/opt/rustup/bin", "/usr/local/opt/rustup/bin")
# How much debug information a debug build carries, and what it carries unless something chooses: enough for a panic's
# file and line. The full information is most of an Android program's size (README.md, Cargo builds for Android).
DEBUG = "CARGO_PROFILE_DEV_DEBUG"
LINES = "line-tables-only"
# What this run puts on the emulator, and the copy of the checkout's files in it.
FOLDER = "/data/local/tmp/queuekeeper"
COPY_TIMEOUT = 600
# The status of a command that Ctrl-C ended, as a shell gives it.
INTERRUPTED = 130


def said(text):
    print(f"qk android cargo: {text}", file=sys.stderr, flush=True)


def compilers(ndk, api):
    """The variables that name the NDK's linker, compilers and archiver to Cargo and to the cc crate, each target's."""
    tools = next(iter(sorted(ndk.glob("toolchains/llvm/prebuilt/*/bin"))), ndk / "toolchains/llvm/prebuilt")
    found = {}
    for target, (prefix, _) in TARGETS.items():
        compiler = tools / f"{prefix}{api}-clang"
        if not os.access(compiler, os.X_OK):
            raise sdk.Missing(f"the Android NDK at {ndk} has no compiler for API level {api}: {compiler} is missing")
        name = target.replace("-", "_")
        found |= {f"CARGO_TARGET_{name.upper()}_LINKER": str(compiler), f"CC_{name}": str(compiler),
                  f"CXX_{name}": f"{compiler}++", f"AR_{name}": str(tools / "llvm-ar")}
    return found


def rustup_first(environ):
    """environ with rustup's cargo and rustc ahead of any other on the PATH, when this Mac has rustup."""
    for folder in (Path(name).expanduser() for name in RUSTUP):
        if all(os.access(folder / name, os.X_OK) for name in ("rustup", "cargo")):
            return {**environ, "PATH": os.pathsep.join([str(folder), environ.get("PATH", os.defpath)])}
    return environ


def option(words, name):
    """The value of Cargo's option name in words, given as `NAME VALUE` or `NAME=VALUE`, or None. What follows -- is
    the program's."""
    own = words[:words.index("--")] if "--" in words else words
    for index, word in enumerate(own):
        if word == name and index + 1 < len(own): return own[index + 1]
        if word.startswith(name + "="): return word.partition("=")[2]
    return None


def chosen_debug(cargo, words, environ):
    """The file in which the project or its user chooses the dev profile's debug information, or None: the workspace's
    Cargo.toml, or a .cargo/config.toml that Cargo reads. The variable would override both. A file that cannot be read
    is Cargo's to report."""
    manifest = option(words, "--manifest-path")
    files = []
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        located = subprocess.run([cargo, "locate-project", "--workspace", "--message-format", "plain",
                                  *(["--manifest-path", manifest] if manifest else [])],
                                 capture_output=True, text=True, timeout=60, env=environ)
        if located.returncode == 0: files.append(Path(located.stdout.strip()))
    here = Path.cwd()
    folders = [*(folder / ".cargo" for folder in (here, *here.parents)),
               Path(environ.get("CARGO_HOME") or "~/.cargo").expanduser()]
    files += [folder / name for folder in folders for name in ("config.toml", "config")]
    for path in files:
        with contextlib.suppress(OSError, ValueError, AttributeError):
            if "debug" in tomllib.loads(path.read_text()).get("profile", {}).get("dev", {}): return path
    return None


def passed_names(wanted, environ):
    """The names of the variables in environ that android.cargo.pass passes on to the programs."""
    return [name for name in environ if any(fnmatch.fnmatchcase(name, pattern) for pattern in wanted["pass"])]


def caller_variables(config, environ):
    """The variables set in environ that the programs get from the shell that starts the command
    (plugins.CALLER_VARIABLES): the ones the project passes on, but for those it sets itself. RUST_* pass too, but
    no test of the project's depends on one that it does not name."""
    wanted = settings.cargo(config)
    return sorted(set(passed_names(wanted, environ)) - wanted["environment"].keys())


class Emulator:
    """The pool emulator that one Cargo command's programs run on: taken for the first of them, with the project's
    files copied to it, and released by close()."""

    def __init__(self, args, root, wanted, logs):
        self.args, self.root, self.wanted, self.logs = args, root, wanted, logs
        self.lease = None
        self.held = contextlib.ExitStack()
        self.failure = None        # why a program could not be run, which is no program's failure
        self.failed = False        # whether a program that ran failed
        self.copies = {}           # a path that a variable passed on names -> its copy's on the emulator
        self.made = set()          # the folders on the emulator that programs were started in
        self.checkout = f"{FOLDER}/checkout"

    def answer(self, request):
        """What a runner is told: where and how to run its program, or the error for which it cannot. A runner that
        says how its program ended is told nothing."""
        if "status" in request:
            self.failed = self.failed or request["status"] != 0
            return {}
        if "failure" in request:
            self.failure = self.failure or request["failure"]
            return {}
        if self.failure: return {"error": self.failure}
        try:
            if self.lease is None: self.take()
            self.runs(request["target"])
            return {"adb": sdk.tool("adb"), "serial": self.lease.serial, "folder": FOLDER,
                    "directory": self.directory(Path(request["directory"])),
                    "environment": self.environment(request["environment"])}
        except (TimeoutError, RuntimeError, OSError, ValueError) as error:
            self.failure = str(error)
            return {"error": self.failure}

    def take(self):
        args = self.args
        if not args.pool: raise ValueError("name the emulator pool: emulatorPool in queuekeeper.json, or --pool")
        if not args.owner: raise ValueError(f"name the session: --owner, or {device_record.OWNER}")
        pool = emulator_pool.Pool(args.pool, args.owner, logs=self.logs / "emulators", said=said, alone=True)
        purpose = f"qk android cargo {' '.join(args.cargo[:1])}"
        self.lease = pool.take(args.image, args.device, purpose=purpose, boot_timeout=args.boot_timeout)
        self.held.callback(pool.release, self.lease, outcome=f"Ran {purpose}")
        # What a program prints is in the lane's own log. The emulator's CPU use is not a program's progress.
        output = self.logs / "programs"
        output.touch()
        self.held.enter_context(processes.reporting(output, emulator_processes(self.lease)))
        for name in self.wanted["files"]: self.copy(self.root / name, f"{self.checkout}/{Path(name)}")

    def close(self):
        self.held.close()

    def runs(self, target):
        """Refuse a target whose programs the emulator cannot run, which the shell there would report as a failure."""
        listed = adb.prop(self.lease.serial, "ro.product.cpu.abilist")
        if TARGETS[target][1] not in listed.split(","):
            raise ValueError(f"{target} programs do not run on {self.args.image}, whose emulator runs {listed}: name "
                             "another --image, or build them with --no-run")

    def copy(self, source, place):
        """Copy source, a file or folder on this Mac, to the path place on the emulator."""
        parent, _, name = place.rpartition("/")
        if name != source.name: raise ValueError(f"{source} cannot be copied to {place}")
        self.make(parent)
        adb.run(["push", str(source), parent + "/"], serial=self.lease.serial, timeout=COPY_TIMEOUT,
                stoppable=True)

    def make(self, folder):
        adb.shell(self.lease.serial, "mkdir", "-p", shlex.quote(folder))

    def directory(self, current):
        """The folder on the emulator for the one a program was started in, which for a test is its package's."""
        inside = current.is_relative_to(self.root)
        folder = str(Path(self.checkout, current.relative_to(self.root))) if inside else self.checkout
        if folder not in self.made: self.make(folder)
        self.made.add(folder)
        return folder

    def environment(self, offered):
        """The variables a program gets on the emulator: of those its runner has here, Rust's own and the ones the
        project passes on, and then the ones the project sets."""
        passed = {name: offered[name] for name in passed_names(self.wanted, offered)}
        return {**{name: value for name, value in offered.items() if name.startswith("RUST_")},
                **{name: self.passed(name, value) for name, value in passed.items()},
                **{name: value.replace("{checkout}", self.checkout)
                   for name, value in self.wanted["environment"].items()}}

    def passed(self, name, value):
        """value, or when it is the path of a file or folder on this Mac, the path of its copy on the emulator."""
        if not os.path.isabs(value) or not os.path.exists(value): return value
        path = Path(value).resolve()
        if path == self.root: return self.checkout
        if self.root.is_relative_to(path):
            raise ValueError(f"{name} is {value}, a folder that holds the whole checkout, which is not copied")
        if path not in self.copies:
            place = Path(self.checkout, path.relative_to(self.root)) if path.is_relative_to(self.root) else \
                Path(FOLDER, "passed", name, path.name)
            self.copy(path, str(place))
            self.copies[path] = str(place)
        return self.copies[path]


def runners(folder, address):
    """The variables that have Cargo run each target's programs through cargo_runner.py. Cargo splits a runner's
    command at its spaces, so each is a script in folder, whose own path has none."""
    found = {}
    for target in TARGETS:
        script = folder / f"run-{target}"
        command = shlex.join([sys.executable, cargo_runner.__file__, address, target])
        script.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
        script.chmod(0o700)
        found[f"CARGO_TARGET_{target.replace('-', '_').upper()}_RUNNER"] = str(script)
    return found


def run(command, environ, emulator, listener, address):
    """Run command, Cargo's, and answer its runners until it ends; its status as a shell gives it. A stop of this
    command ends Cargo and raises processes.Interrupted."""
    process = subprocess.Popen(command, env=environ)

    def ended():
        process.wait()
        with contextlib.suppress(OSError), Client(address, "AF_UNIX") as mine: mine.send(None)

    threading.Thread(target=ended, daemon=True).start()
    with adb.ended_by_stop(process, "Cargo"):
        status = answered(process, emulator, listener)
    return status if status >= 0 else 128 - status


def answered(process, emulator, listener):
    """Answer the runners of process, Cargo's, until it ends; its status."""
    try:
        while True:
            # A runner that was stopped before it asked, or before it read its answer, is Cargo's to report.
            with contextlib.suppress(EOFError, ConnectionError), listener.accept() as asking:
                request = asking.recv()
                if request is None: break
                asking.send(emulator.answer(request))
    finally:
        if process.poll() is None: process.terminate()
        status = process.wait()
    return status


def parse(argv, config):
    parser = argparse.ArgumentParser(prog="qk android cargo", description=__doc__.split("\n\n")[0],
                                     epilog="\n\n".join(__doc__.split("\n\n")[1:3]),
                                     usage="qk android cargo [OPTIONS] COMMAND [CARGO'S ARGUMENTS ...]",
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api", type=int, default=None,
                        help=f"the API level to build for (default: android.cargo.api, else {settings.CARGO['api']})")
    parser.add_argument("--device", default=emulator_pool.DEVICE, metavar="PROFILE",
                        help=f"the hardware profile of the emulator (default {emulator_pool.DEVICE})")
    parser.add_argument("--image", default=emulator_pool.IMAGE,
                        help=f"the emulator's system image (default {emulator_pool.IMAGE})")
    parser.add_argument("--boot-timeout", type=float, default=emulator_pool.BOOT_TIMEOUT)
    parser.add_argument("--pool", default=config.get("emulatorPool"),
                        help="the pool's name (default: emulatorPool in queuekeeper.json)")
    parser.add_argument("--owner", default=device_record.default_owner())
    parser.add_argument("cargo", nargs=argparse.REMAINDER, metavar="COMMAND", help="Cargo's command and its arguments")
    args = parser.parse_args(argv)
    if not args.cargo: parser.error("name Cargo's command, such as test or build")
    return args


def main(argv, project=None):
    root = Path(project or Path.cwd()).resolve()
    try: config = json.loads((root / "queuekeeper.json").read_text())
    except (OSError, ValueError): config = {}
    args, wanted = parse(argv, config), settings.cargo(config)
    environ = rustup_first(sdk.environment())
    cargo = environ.get("CARGO") or "cargo"
    try:
        ndk, version = sdk.ndk(wanted["ndk"])
        api = args.api or wanted["api"]
        environ |= {**compilers(ndk, api), "ANDROID_NDK_HOME": str(ndk)}
    except sdk.Missing as error:
        said(f"unmeasured, nothing ran: {error}")
        return lane_results.UNMEASURED
    if not option(args.cargo, "--target"): environ.setdefault("CARGO_BUILD_TARGET", TARGET)
    if DEBUG not in environ and not (file := chosen_debug(cargo, args.cargo, environ)): environ[DEBUG] = LINES
    debug = environ[DEBUG] if DEBUG in environ else f"as {file} says"
    said(f"NDK {version} at {ndk}, API level {api}, debug information in debug builds: {debug}")
    logs = Path(os.environ.get(RESULTS_VARIABLE, root / ".build/queuekeeper")) / "android-cargo"
    logs.mkdir(parents=True, exist_ok=True)
    emulator = Emulator(args, root, wanted, logs)
    # In /tmp, since a socket's path has at most 104 bytes on macOS.
    with adb.stops_carried_out(), tempfile.TemporaryDirectory(prefix="qk-cargo-", dir="/tmp") as folder:
        address = f"{folder}/emulator"
        environ |= runners(Path(folder), address)
        try:
            with Listener(address, "AF_UNIX", backlog=64) as listener:
                status = run([cargo, *args.cargo], environ, emulator, listener, address)
        except FileNotFoundError:
            said(f"unmeasured, nothing ran: {cargo} is not on the PATH")
            return lane_results.UNMEASURED
        except KeyboardInterrupt:
            said("interrupted")
            return INTERRUPTED
        finally:
            emulator.close()
    if emulator.failure and not emulator.failed:
        said(f"unmeasured, a program could not be run: {emulator.failure}")
        return lane_results.UNMEASURED
    return status
