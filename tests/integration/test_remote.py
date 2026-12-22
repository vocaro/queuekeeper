from concurrent.futures import ThreadPoolExecutor
import ast
import base64
import builtins
import contextlib
from datetime import datetime, timedelta, timezone
import fcntl
import gc
import hashlib
import importlib.util
import itertools
from io import BytesIO, StringIO
import json
import os
import plistlib
from pathlib import Path
import re
import shlex
import shutil
import signal
import socket
import subprocess
import symtable
import sys
import tempfile
import threading
import time
import unittest
import uuid
import zlib
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper.checkout import source_paths
from queuekeeper import budgets, cli, config, farm, lane_report, lane_results, lane_timing, merge_queue, offload_host, processes, remote, resources
from queuekeeper_apple import device_notifications, disk as apple_disk, doctor as apple_doctor, host_hooks as apple_host_hooks
from queuekeeper_apple.simulators import runtimes as simulator_runtimes
from queuekeeper_apple.simulators import runtime_host
from queuekeeper_mobile import devices, leases
from queuekeeper import disk as disk_module, plugins
from queuekeeper import waiting
import host_isolation
from test_support import apple_host  # noqa: F401 -- registers Apple, Mobile and Mac desktop
from host_isolation import stretched
from test_support import farm as farm_fixture
from test_support.runtime_images import delete_image, write_inventory

# Shard the fake-farm dispatch tests individually: together their real Queuekeeper runs can bound the suite.
# RemoteReportingTests groups the short, in-process controls separately.
shard_by = "test"

# remote.advertised as it is, before any test patches it.
ADVERTISED = remote.advertised


# Stands in for ssh: another Mac is a home directory on this Mac. Like sshd, it runs the
# command in that home through a shell, and git's own ssh transport reaches it the same way.
# `ssh -G fake` names this Mac's loopback address and FAKE_PORT, where the test listens as another
# Mac's sshd would, or FAKE_HOSTNAME instead, and so does each alias FAKE_ALIASES names, as
# ~/.ssh/config would define it; any other name is an alias that ~/.ssh/config does not define,
# which ssh resolves to itself. FAKE_UNREACHABLE makes it fail as ssh does when
# another Mac's name does not resolve, FAKE_DENIED as it does when another Mac refuses the
# login, and FAKE_SSH_SAYS fail with the lines it holds, as ssh says them of a failure of its own.
# FAKE_TMPDIR gives another Mac a temporary directory of its own, and FAKE_DEVICE_RECORD its
# device record, which is never this Mac's. FAKE_BUSY_LIMIT sets another Mac's HEAVY_BUSY_LIMIT apart
# from this Mac's, which both read from the one environment otherwise: 0 puts it over its limit at any CPU reading.
# FAKE_SCREEN_IOREG names the recorded IORegistry another Mac reads its screen from, and this Mac's
# QUEUEKEEPER_SCREEN_IOREG never reaches it (offload_host.SCREEN_RECORDING).
# FAKE_HOMES names a directory in which a host with a directory of its own name is a Mac apart: that is its home, and
# beside it are its heavy-work queue, its temporary directory and its device record, so that a farm of several Macs
# has one of each for each Mac. A host with none there is the one Mac FAKE_HOME gives. A file HOST.busy-limit there
# sets that Mac's HEAVY_BUSY_LIMIT apart from the others', which all read this Mac's one real CPU: the Mac with the
# highest has the most headroom, and is the choice among those with room.
FAKE_SSH = """#!/bin/sh
if [ "$1" = -G ]; then
    case " fake $FAKE_ALIASES " in
        *" $2 "*) printf 'hostname %s\\nport %s\\naddressfamily any\\n' "${FAKE_HOSTNAME:-127.0.0.1}" "$FAKE_PORT" ;;
        *) printf 'hostname %s\\nport 22\\n' "$2" ;;
    esac
    exit 0
fi
while [ $# -gt 0 ]; do
    case "$1" in
        -o|-p|-i|-l|-F|-J) shift 2 ;;
        -*) shift ;;
        *) break ;;
    esac
done
if [ -n "$FAKE_UNREACHABLE" ]; then
    echo "ssh: Could not resolve hostname $1: nodename nor servname provided, or not known" >&2
    exit 255
fi
if [ -n "$FAKE_DENIED" ]; then
    echo "someone@$1: Permission denied (publickey,password,keyboard-interactive)." >&2
    exit 255
fi
if [ -n "$FAKE_SSH_SAYS" ]; then
    printf '%s\\n' "$FAKE_SSH_SAYS" >&2
    exit 255
fi
if [ -n "$FAKE_HOMES" ] && [ -d "$FAKE_HOMES/$1" ]; then
    FAKE_HOME="$FAKE_HOMES/$1" FAKE_SLOTS="$FAKE_HOMES/$1.slots" FAKE_GATE="$FAKE_HOMES/$1.gate"
    FAKE_TMPDIR="$FAKE_HOMES/$1.tmp" FAKE_DEVICE_RECORD="$FAKE_HOMES/$1.device-handoff.json"
fi
if [ -n "$FAKE_HOMES" ] && [ -f "$FAKE_HOMES/$1.busy-limit" ]; then
    FAKE_BUSY_LIMIT=$(cat "$FAKE_HOMES/$1.busy-limit")
fi
shift
cd "$FAKE_HOME" || exit 255
# Another Mac has its own heavy-work queue.
HOME="$FAKE_HOME" SHELL="$FAKE_SHELL" HEAVY_SLOT_DIR="$FAKE_SLOTS" QUEUEKEEPER_GATE_LOCK_FILE="$FAKE_GATE" \
    TMPDIR="${FAKE_TMPDIR:-$TMPDIR}" QUEUEKEEPER_DEVICE_RECORD="${FAKE_DEVICE_RECORD:-$FAKE_HOME/device-handoff.json}" \
    exec env -u QUEUEKEEPER_SCREEN_IOREG -u QUEUEKEEPER_TIMEOUT_CALIBRATION_EXCLUDE ${FAKE_BUSY_LIMIT:+"HEAVY_BUSY_LIMIT=$FAKE_BUSY_LIMIT"} \
    ${FAKE_SCREEN_IOREG:+"QUEUEKEEPER_SCREEN_IOREG=$FAKE_SCREEN_IOREG"} \
    ${FAKE_SCROLL_BARS:+"QUEUEKEEPER_SCROLL_BARS_RECORDING=$FAKE_SCROLL_BARS"} /bin/sh -c "$*"
"""
# A login shell that reads no profile, so the test's PATH reaches another Mac.
FAKE_SHELL = """#!/bin/sh
[ "$1" = -l ] && shift
exec /bin/sh "$@"
"""
# How long an --if-free admission waits in the toolkit RemoteTests sends (free_wait).
FARM_FREE_WAIT = 1


def fixture_git_path(tools):
    """Keep real Git, but select Apple's underlying binary once rather than starting its /usr/bin launcher for
    every fixture command (#493). Leave custom Git alone, and fall back if Xcode cannot name the same version.
    Only Git is added: putting Xcode's entire bin directory on PATH would change the tests' other tools too."""
    path = os.environ["PATH"]
    if shutil.which("git") != "/usr/bin/git": return path
    try:
        found = subprocess.run(["/usr/bin/xcrun", "--find", "git"], capture_output=True, text=True, timeout=stretched(10))
        native = Path(found.stdout.strip())
        if found.returncode or not native.is_file() or native == Path("/usr/bin/git"): return path
        versions = [subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=stretched(10))
                    for binary in ("/usr/bin/git", str(native))]
    except (OSError, subprocess.SubprocessError): return path
    if any(item.returncode for item in versions) or not versions[0].stdout.strip() \
            or versions[0].stdout.strip() != versions[1].stdout.strip(): return path
    directory = tools / "native-git"
    directory.mkdir()
    # This is the actual executable, like the fixture's python3 symlink, not a stand-in.
    (directory / "git").symlink_to(native)
    return f"{directory}{os.pathsep}{path}"


def free_wait(toolkit, seconds, now=remote.FREE_WAIT):
    """Give a toolkit copy's resources an --if-free wait (FREE_WAIT) of seconds in place of now, as the Macs that run
    it read it: they get its text, so nothing patched in this process reaches them. A limit no longer found fails the
    test here, rather than leaving the wait unchanged unnoticed. Returns seconds."""
    path = Path(toolkit) / "src/python/queuekeeper/resources.py"
    source, fixed = path.read_text(), f"FREE_WAIT, BUSY = {now}, {remote.BUSY}"
    if fixed not in source: raise AssertionError(f"{path} no longer says {fixed!r}")
    path.write_text(source.replace(fixed, f"FREE_WAIT, BUSY = {seconds}, {remote.BUSY}"))
    return seconds
def fake_census(tools, home=None):
    """Give the Macs a test dispatches to a process census of their own, so that what they list does not depend on the
    time to list every process on this Mac, which a loaded Mac took longest to answer, a few times in each dispatch
    (vocaro/queuekeeper#493). `ps -axww` and `lsof -d cwd`, as offload_host's census and toolkit update ask them, answer
    from tools/ps.txt and tools/lsof.txt on any home but this Mac's own, which a test rewrites to put a process there;
    anything else, and anything on this Mac, runs the real tool. By default only launchd is listed, as on a Mac that
    runs nothing of the account's. Returns the two listings' paths."""
    home = str(Path.home() if home is None else home)
    ps, lsof = tools / "ps.txt", tools / "lsof.txt"
    ps.write_text("1 0 0 Sat Nov 7 00:00:00 2026 /System/fake-launchd\n")
    lsof.write_text("p1\nn/\n")
    for name, arguments, listing in [("ps", "-axww -o pid=,ppid=,uid=,lstart=,args=", ps),
                                     ("lsof", f"-nPw -a -u {os.getuid()} -d cwd -Fpn", lsof)]:
        real = shutil.which(name)
        fallback = f'exec {shlex.quote(real)} "$@"' if real else "exit 127"
        host_isolation.executable(tools / name,
            f'#!/bin/sh\nif [ "$HOME" != {shlex.quote(home)} ] && [ "$*" = {shlex.quote(arguments)} ]; then\n'
            f'    exec /bin/cat {shlex.quote(str(listing))}\nfi\n{fallback}\n')
    return ps, lsof


# Recorded `ioreg -n Root -d1 -a` of each Mac's unlocked screens (tests/test_screen.py).
SCREENS = Path(__file__).resolve().parents[1] / "mac_desktop/fixtures/ScreenState"
# Well-formed, invented identifiers: a hardware UDID, an adb serial and a simulator UUID.
PHONE = "00008130-001A2C3E0C38001C"
ANDROID_PHONE = "33041FDH2000QK"
DUO = "5B0E6C51-2D3A-4F7B-9C1E-0A4B8D2F6E13"
# An invented code-signing identity's SHA-1, forty hex digits as an older device's UDID is.
IDENTITY = "96DAB4C8A3D308C37BCC5C7E987AB6FE05F16008"
TABLET = "00008120-0016A4C21E8B401E"


class Watches:
    """device_notifications.watch as a leased run reaches it: each watch's stop answers what it saw, in turn."""

    def __init__(self, *seen):
        self.seen, self.devices = list(seen), []

    def __call__(self, udid):
        self.devices.append(udid)
        seen = self.seen.pop(0) if self.seen else {"watched": True, "presented": 0}
        return type("Watch", (), {"stop": lambda _self: seen})()


BANNER = {"watched": True, "presented": 1, "first": "00:52:13"}
# A lane that says it has started, then puts its PID in .build/NAME.pid, whole, and waits to be stopped.
NAP = ("import os, pathlib, sys, time; name = sys.argv[1]; print(name, 'started', flush=True); "
       "partial = pathlib.Path('.build', name + '.partial'); partial.write_text(str(os.getpid())); "
       "partial.rename(pathlib.Path('.build', name + '.pid')); time.sleep(300)")
# Stands in for ssh in front of FAKE_SSH, whose path FAKE_SSH_REAL names: the connection that carries
# a run (its command holds the plan's work) is lost once the file FAKE_DROP names exists. ssh then
# says why, as it does when another Mac stops answering, and exits 255; the end of the second
# Mac's standard input is its end of the connection closing. A connection that collects a run adds a
# line to the file FAKE_CONNECTIONS names, and is refused with FAKE_NO_RECONNECT, as another Mac no
# longer reachable refuses it; first, FAKE_KILL_RUNNER names a checkout's slot lock, whose holder,
# offload_host.py, is killed, as a restart of another Mac would end it.
DROPPING_SSH = """#!/bin/sh
case "$*" in
    *'"work": ['*) exec "$FAKE_PYTHON" "$FAKE_DROPPER" "$@" ;;
    *'{"reattach": {"root"'*)
        [ -n "$FAKE_CONNECTIONS" ] && echo reattach >> "$FAKE_CONNECTIONS"
        if [ -n "$FAKE_KILL_RUNNER" ] && [ ! -e "$FAKE_KILL_RUNNER.killed" ]; then
            "$FAKE_PYTHON" -c "import json, os, sys, time; pid = json.load(open(sys.argv[1]))['pid']; os.kill(pid, 9)
while True:
    try: os.kill(pid, 0); time.sleep(0.05)
    except ProcessLookupError: break" "$FAKE_KILL_RUNNER"
            : > "$FAKE_KILL_RUNNER.killed"
        fi
        if [ -n "$FAKE_NO_RECONNECT" ]; then
            echo "ssh: connect to host fake port 22: Connection refused" >&2
            exit 255
        fi ;;
esac
exec "$FAKE_SSH_REAL" "$@"
"""
DROPPER = """import os, subprocess, sys, threading, time
arguments = sys.argv[1:]
while arguments[0].startswith("-"):
    arguments = arguments[2:] if arguments[0] in ("-o", "-p", "-i", "-l", "-F", "-J") else arguments[1:]
host, command = arguments[0], " ".join(arguments[1:])
environment = {**os.environ, "HOME": os.environ["FAKE_HOME"], "SHELL": os.environ["FAKE_SHELL"],
               "HEAVY_SLOT_DIR": os.environ["FAKE_SLOTS"], "QUEUEKEEPER_GATE_LOCK_FILE": os.environ["FAKE_GATE"],
               "TMPDIR": os.environ["FAKE_TMPDIR"],
               "QUEUEKEEPER_DEVICE_RECORD": os.environ.get("FAKE_DEVICE_RECORD") or os.environ["FAKE_HOME"] + "/device-handoff.json"}
child = subprocess.Popen(["/bin/sh", "-c", command], cwd=os.environ["FAKE_HOME"], env=environment,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
def forward():
    for line in iter(child.stdout.readline, b""):
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()
def send():
    try:
        for line in iter(sys.stdin.buffer.readline, b""):
            child.stdin.write(line)
            child.stdin.flush()
    except (OSError, ValueError):
        pass
relay = threading.Thread(target=forward, daemon=True)
relay.start()
threading.Thread(target=send, daemon=True).start()
while child.poll() is None and not os.path.exists(os.environ["FAKE_DROP"]):
    time.sleep(0.05)
if child.poll() is None:
    sys.stderr.write(f"Timeout, server {host} not responding.\\n")
    sys.stderr.flush()
    child.stdin.close()
    open(os.environ["FAKE_DROP"] + ".dropped", "w").close()
    os._exit(255)
relay.join()
# Not sys.exit: send() is still blocked in sys.stdin's readline, holding its buffer's lock, and the interpreter's
# shutdown, closing sys.stdin, would find it held and abort, a crash report and a "Python quit unexpectedly" alert
# each time on vocaro/queuekeeper#42.
sys.stdout.flush()
sys.stderr.flush()
os._exit(child.returncode)
"""
# A lane that says it has started, puts its PID in .build/outlast.pid, and goes on only once its connection has
# been lost (DROPPER): what it says after that, its exit status and the file it writes then are another Mac's
# alone, until a later connection collects them. Its first argument is its exit status.
OUTLAST = ("import os, pathlib, sys, time; print('before the drop', flush=True); "
           "mark = pathlib.Path('.build/outlast.pid'); mark.parent.mkdir(exist_ok=True); "
           "part = pathlib.Path('.build/outlast.part'); part.write_text(str(os.getpid())); part.rename(mark); "
           "dropped = pathlib.Path('.build/outlast.pid.dropped')\n"
           "while not dropped.exists(): time.sleep(0.05)\n"
           "pathlib.Path(os.environ['QUEUEKEEPER_RESULTS_DIR'], 'note.txt').write_text('after'); "
           "print('after the drop'); print('Ran 2 tests'); raise SystemExit(int(sys.argv[1]))")
# A connection whose far end went silent without closing, as a Mac's crash or power loss leaves one: once the file
# FAKE_DROP names exists, nothing more of the dispatcher's standard input passes, and another Mac's end stays open
# until the run there ends. In the attached case, forward the acknowledgement first, then drop only heartbeats so
# the final result can still be acknowledged. It stands in for DROPPER.
SILENT = """import os, subprocess, sys, threading
arguments = sys.argv[1:]
while arguments[0].startswith("-"):
    arguments = arguments[2:] if arguments[0] in ("-o", "-p", "-i", "-l", "-F", "-J") else arguments[1:]
environment = {**os.environ, "HOME": os.environ["FAKE_HOME"], "SHELL": os.environ["FAKE_SHELL"],
               "HEAVY_SLOT_DIR": os.environ["FAKE_SLOTS"], "QUEUEKEEPER_GATE_LOCK_FILE": os.environ["FAKE_GATE"],
               "TMPDIR": os.environ["FAKE_TMPDIR"],
               "QUEUEKEEPER_DEVICE_RECORD": os.environ.get("FAKE_DEVICE_RECORD") or os.environ["FAKE_HOME"] + "/device-handoff.json"}
child = subprocess.Popen(["/bin/sh", "-c", " ".join(arguments[1:])], cwd=os.environ["FAKE_HOME"], env=environment,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
marker = os.environ["FAKE_DROP"]
after_attached = os.environ.get("FAKE_SILENT_AFTER_ATTACHED")
def inward():
    while True:
        data = sys.stdin.buffer.readline() if after_attached else os.read(0, 4096)
        if not data: return
        if os.path.exists(marker):
            if not after_attached: return
            if data == b"\\n": continue
        child.stdin.write(data)
        child.stdin.flush()
        if after_attached and data == b"attached\\n":
            with open(marker, "w"): pass
def outward():
    for line in iter(child.stdout.readline, b""):
        try:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
        except OSError:
            return
threading.Thread(target=inward, daemon=True).start()
relay = threading.Thread(target=outward, daemon=True)
relay.start()
status = child.wait()
relay.join(5)
os._exit(status)
"""
# Stands in for ssh in front of FAKE_SSH, whose path FAKE_SSH_REAL names: a push's connection to
# receive-pack goes through RELAY, which FAKE_RELAY names. With FAKE_DROP_PROTOCOL, another Mac
# never sees GIT_PROTOCOL, as a stock macOS sshd, which accepts only LANG and LC_*, never passes it.
RELAYING_SSH = """#!/bin/sh
case "$*" in
    *receive-pack*) exec "$FAKE_PYTHON" "$FAKE_RELAY" "$@" ;;
esac
[ -n "$FAKE_DROP_PROTOCOL" ] && unset GIT_PROTOCOL
exec "$FAKE_SSH_REAL" "$@"
"""
# Runs receive-pack in another Mac's home and counts the bytes that reach it, adding a line with
# them to the file FAKE_PASSED names once the push ends. With FAKE_THROTTLE, it passes that many bytes
# each 0.2 s, as a slow link would, after writing its PID and receive-pack's to FAKE_THROTTLED.
# receive-pack runs in a session of its own, as on another Mac, where a push that ends here closes
# its input and sends it no signal. A bounded push stops it by SIGTERM, so it starts with the stop signals at
# their defaults, whatever the suite's runner ignores.
RELAY = """import os, signal, subprocess, sys, time
for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP): signal.signal(number, signal.SIG_DFL)
arguments = sys.argv[1:]
while arguments[0].startswith("-"):
    arguments = arguments[2:] if arguments[0] in ("-o", "-p", "-i", "-l", "-F", "-J") else arguments[1:]
child = subprocess.Popen(["/bin/sh", "-c", " ".join(arguments[1:])], cwd=os.environ["FAKE_HOME"],
                         env={**os.environ, "HOME": os.environ["FAKE_HOME"]}, stdin=subprocess.PIPE,
                         start_new_session=True)
throttle, passed = int(os.environ.get("FAKE_THROTTLE") or 0), 0
if throttle:
    with open(os.environ["FAKE_THROTTLED"], "w") as marker: marker.write(f"{os.getpid()} {child.pid}\\n")
while True:
    chunk = os.read(0, throttle or 65536)
    if not chunk: break
    try:
        child.stdin.write(chunk)
        child.stdin.flush()
    except BrokenPipeError:
        break
    passed += len(chunk)
    if throttle: time.sleep(0.2)
try: child.stdin.close()
except BrokenPipeError: pass
status = child.wait()
with open(os.environ["FAKE_PASSED"], "a") as counted: counted.write(f"{passed}\\n")
sys.exit(status)
"""
# Runs queuekeeper with the publication of results as the code before historical issue 67 made it, in two
# steps, held between them: once a dispatch has removed .build/queuekeeper/remote/admit, it waits for
# the other to have done so too, up to 10 s, before it renames its own into place.
BARRIER_DRIVER = """import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from queuekeeper import cli, remote
removing = remote.shutil.rmtree
def rmtree(path, *arguments, **options):
    removing(path, *arguments, **options)
    path = Path(path)
    if path.name == "admit" and path.parent.name == "remote":
        mark = Path(os.environ["FAKE_BARRIER"]) / str(os.getpid())
        mark.touch()
        deadline = time.monotonic() + float(os.environ.get("FAKE_BARRIER_LIMIT", "10"))
        while len(list(mark.parent.iterdir())) < 2 and time.monotonic() < deadline: time.sleep(0.05)
remote.shutil.rmtree = rmtree
sys.exit(cli.main(sys.argv[2:]))
"""
# Megabytes enough to tell a push of a commit's whole history from one of what is new, and few
# enough for the suite: random, so that Git cannot compress them.
LARGE = 4 << 20


class Later(datetime):
    """Two hours from now, for an owner's window that has ended."""

    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) + timedelta(hours=2)


def durable_scratch():
    """A test directory outside /private/tmp, which the device record refuses, even when TMPDIR is there."""
    base = Path(tempfile.gettempdir())
    if devices.restart_emptied(base):
        base = Path(subprocess.check_output(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True).strip()) \
            if sys.platform == "darwin" else Path(__file__).resolve().parents[2] / ".build"
        base.mkdir(exist_ok=True)
    return tempfile.TemporaryDirectory(dir=base)


def git(directory, *arguments):
    return subprocess.run(["git", "-C", str(directory), *arguments], check=True, capture_output=True,
                          text=True).stdout.strip()


def commit_staged(directory):
    git(directory, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "state")


def commit_all(directory):
    git(directory, "add", "-A")
    commit_staged(directory)
    return git(directory, "rev-parse", "HEAD")


@contextlib.contextmanager
def ignored_exceptions():
    """Collect what Python would print as "Exception ignored", such as a file's failure at its finalization."""
    ignored = []
    with patch.object(sys, "unraisablehook", lambda raised: ignored.append(
            f"{raised.err_msg or 'Exception ignored in'}: {raised.object!r}: {raised.exc_value!r}")):
        yield ignored


class HostCommandTests(unittest.TestCase):
    """The self-contained host program, including the login shell's second quoting layer."""

    def test_toolchain_answer_reports_identity_without_the_platforms_inventory(self):
        # The default Xcode and the selected Xcode's runtimes are the Apple plugin's (runtime_host.inventory).
        for selected_xcode in ("Xcode selected", None):
            with self.subTest(xcode=selected_xcode), \
                    patch.object(offload_host, "identity", return_value={"name": "Example", "xcode": selected_xcode}), \
                    patch.object(offload_host, "output") as output, \
                    patch.object(offload_host, "device_record", return_value={"deferTo": None}), \
                    patch.object(offload_host, "python_crash_reports", return_value=[]), \
                    patch.object(offload_host, "host_health", return_value=None), \
                    patch.object(offload_host.shutil, "which", return_value=None):
                result = offload_host.answer({"toolchain": "/Applications/Selected/Contents/Developer"})
                self.assertEqual(result, {"name": "Example", "xcode": selected_xcode,
                                          "deviceRecord": {"deferTo": None}, "pythonCrashes": [], "hostHealth": None,
                                          "qkOnPath": None})
                output.assert_not_called()

    def test_the_maintained_program_and_large_request_fit_the_ssh_packet(self):
        source = Path(offload_host.__file__).read_text()
        helper = ("print('transport fixture')\n" * 400)[:9550]
        request = json.dumps({"work": ["python3", "-c", helper]})
        # OpenSSH's packet.c bounds the entire packet at 256 KiB. The former command alone exceeds it;
        # the compressed command leaves room for the SSH channel-request fields and project metadata. A request
        # this large is a plan, which is sent the part of the program it runs (remote.plan_program).
        former = remote.login(shlex.join(["python3", "-c", source, request]))
        source = remote.plan_program(source)
        command = remote.host_command(source, request)
        self.assertGreater(len(former.encode()), 256 * 1024)
        self.assertLess(len(remote.login(command).encode()), 128 * 1024)
        python, option, program, sent = shlex.split(command)
        self.assertEqual((python, option, sent), ("python3", "-c", request))
        packed = max((node.value for node in ast.walk(ast.parse(program))
                      if isinstance(node, ast.Constant) and isinstance(node.value, str)), key=len)
        decoded = zlib.decompress(base64.b64decode(packed))
        self.assertEqual(decoded, source.encode("utf-8"))
        self.assertEqual(hashlib.sha256(decoded).digest(), hashlib.sha256(source.encode()).digest())

    @staticmethod
    def unresolved(program):
        """Each name program reads at its top level, or as a global inside a function or class, that nothing at its
        top level defines and Python does not build in, with the scopes that read it."""
        top = symtable.symtable(program, "<host>", "exec")
        defined = {symbol.get_name() for symbol in top.get_symbols()
                   if symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace()} | set(dir(builtins))
        missing = {}

        def visit(table):
            for symbol in table.get_symbols():
                if symbol.is_referenced() and (table is top or symbol.is_global()) and symbol.get_name() not in defined:
                    missing.setdefault(symbol.get_name(), set()).add(table.get_name())
            for child in table.get_children(): visit(child)

        visit(top)
        return missing

    def test_a_plan_is_sent_only_the_part_of_the_program_it_runs_with_room_to_grow(self):
        # vocaro/queuekeeper#216: the whole file with a large plan had 205 bytes left of the 128 KiB kept for the
        # command, so that almost any addition to the file failed the test above.
        source = Path(offload_host.__file__).read_text()
        program = remote.plan_program(source)
        helper = ("print('transport fixture')\n" * 400)[:9550]
        request = json.dumps({"work": ["python3", "-c", helper]})
        sent = len(remote.login(remote.host_command(program, request)).encode())
        # A third of the 128 KiB is the room this leaves the file's dispatching part and a plan's JSON to grow by.
        self.assertLess(sent, 128 * 1024 * 2 // 3, "a plan's command has less than a third of its 128 KiB left")
        # The file's own lines, each as it is or blank, so that a traceback from another Mac names the file's line.
        whole, part = source.splitlines(), program.splitlines()
        self.assertIsNotNone(ast.get_docstring(ast.parse(source)))
        self.assertIsNone(ast.get_docstring(ast.parse(program)))
        self.assertEqual(len(part), len(whole))
        self.assertFalse([number for number, (was, now) in enumerate(zip(whole, part), 1) if now not in (was, "")])
        compile(program, "<host>", "exec")
        # Everything a plan or a reattach runs is there: the only names nothing defines are the two the file's last
        # statement reads for the other requests, which are sent the whole file.
        self.assertEqual(self.unresolved(source), {})
        self.assertEqual(self.unresolved(program), {"answer": {"top"}, "keep_unlocked": {"top"}})
        kept = {node.name for node in ast.parse(program).body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
        # altered too, by which a gate's lane on another Mac says what it changed of its tree (vocaro/queuekeeper#264).
        self.assertLessEqual({"main", "reattach", "claim", "place", "step", "watch", "Journal", "screen", "altered"},
                             kept)
        self.assertFalse(kept & {"answer", "admissions_now", "capacity", "leftovers", "update_toolkit", "keep_unlocked"})

    def test_the_part_a_plan_is_sent_follows_what_its_entries_read(self):
        source = ("import json\nLIMIT = helper_for_a_constant()\n\n# About unused.\n# Two lines of it.\n"
                  "def unused():\n    return other()\n\n@decorated\ndef other(): pass\n\n"
                  "def helper_for_a_constant(): return 1\n\nclass Kept:\n    def method(self): return deep()\n\n"
                  "def deep(): return LIMIT\n\ndef main(plan): return Kept().method()\n\ndef reattach(request): pass\n\n"
                  "if __name__ == '__main__':\n    unused() if False else main({})\n")
        program = remote.plan_program(source)
        self.assertEqual(program.splitlines()[3:10], [""] * 7)
        self.assertEqual({node.name for node in ast.parse(program).body if hasattr(node, "name")},
                         {"helper_for_a_constant", "Kept", "deep", "main", "reattach"})
        # A source with no such entry, as a test's stand-in has none, and one that does not parse, go whole.
        self.assertEqual(remote.plan_program("def main(plan): pass\n"), "def main(plan): pass\n")
        self.assertEqual(remote.plan_program("def main(:\n"), "def main(:\n")
        # A docstring that shares a line with executable code, or is read by the program, must stay.
        for first, use in (('"intro"; value = 1', "value"), ('"intro"', "__doc__")):
            source = f"{first}\ndef main(plan): return {use}\ndef reattach(request): pass\n"
            self.assertEqual(remote.plan_program(source), source)
        # Full-line comments in reachable code need not be sent, but embedded script
        # text is data and the blank lines preserve source traceback line numbers.
        source = 'def main(plan):\n    # explain\n    return """line\n# script text\n"""\ndef reattach(request): pass\n'
        program = remote.plan_program(source)
        self.assertEqual(program.splitlines()[1], "")
        self.assertEqual(program.splitlines()[3], "# script text")
        self.assertEqual(len(source.splitlines()), len(program.splitlines()))

    def test_a_question_is_sent_the_whole_program_within_the_ssh_packet(self):
        # A question's request is short and has a fixed shape, so the whole file goes with it. Three quarters of
        # OpenSSH's 256 KiB packet is the bound: the rest is for the request and the channel's own fields.
        source = Path(offload_host.__file__).read_text()
        request = json.dumps({"leftovers": remote.ROOT, "advertise": ["repository.git"] * 8, "reap": {"pool": "p" * 400}})
        self.assertLess(len(remote.login(remote.host_command(source, request)).encode()), 192 * 1024)

    def test_bootstrap_preserves_main_unicode_arguments_stdin_and_exit_status(self):
        source = "import json, sys\nprint(json.dumps([__name__, 'café 漢字', sys.argv, sys.stdin.read()]))\nsys.exit(7)\n"
        request = json.dumps({"quote": "'\"\\\n", "word": "café"})
        arguments = shlex.split(remote.host_command(source, request))
        done = subprocess.run([sys.executable, *arguments[1:]], input="attached\nreceived\nstop\n",
                              text=True, capture_output=True)
        self.assertEqual(done.returncode, 7, done.stderr)
        self.assertEqual(json.loads(done.stdout),
                         ["__main__", "café 漢字", ["-c", request], "attached\nreceived\nstop\n"])

    def test_bootstrap_keeps_the_host_source_line_in_tracebacks(self):
        arguments = shlex.split(remote.host_command("# first\nraise RuntimeError('host failure')\n", "{}"))
        done = subprocess.run([sys.executable, *arguments[1:]], capture_output=True, text=True)
        self.assertEqual(done.returncode, 1)
        self.assertIn('File "<string>", line 2', done.stderr)
        self.assertIn("RuntimeError: host failure", done.stderr)


class ChannelWriterTests(unittest.TestCase):
    """The dispatcher's writer on a connection that has ended."""

    def ended(self):
        channel = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.PIPE)
        channel.wait()
        return channel

    def test_a_word_after_the_end_is_dropped_without_a_finalization_traceback(self):
        # Positive control: a word the ended connection could not take stays buffered, and finalizing its writer
        # reports the broken pipe as an ignored exception, which is what the dispatch printed.
        with ignored_exceptions() as ignored:
            channel = self.ended()
            remote.tell(channel, b"")
            del channel
            gc.collect()
        self.assertEqual(len(ignored), 1, ignored)
        self.assertIn("BrokenPipeError", ignored[0])
        # Hung up, the writer holds nothing for its finalizer.
        with ignored_exceptions() as ignored:
            channel = self.ended()
            remote.tell(channel, b"")
            remote.tell(channel, b"stop")
            remote.hang_up(channel)
            self.assertTrue(channel.stdin.closed)
            remote.tell(channel, b"")  # A heartbeat that wakes after the hang-up says nothing, and raises nothing.
            remote.hang_up(channel)
            del channel
            gc.collect()
        self.assertEqual(ignored, [])

    def test_a_hang_up_with_nothing_buffered_is_silent(self):
        with ignored_exceptions() as ignored:
            channel = self.ended()
            remote.hang_up(channel)
            del channel
            gc.collect()
        self.assertEqual(ignored, [])

    def test_a_writer_failure_other_than_the_ended_connection_is_raised(self):
        # Negative control: only the broken pipe of a connection that has ended is expected at the hang-up.
        class Writer:
            def close(self): raise OSError(5, "Input/output error")
        class Channel:
            stdin = Writer()
        with self.assertRaisesRegex(OSError, "Input/output error"):
            remote.hang_up(Channel())

    def test_the_heartbeat_says_nothing_once_the_connection_has_ended(self):
        said = []
        class Channel:
            ends = iter([None, None, 0])
            def poll(self): return next(self.ends)
        with patch.object(remote, "tell", lambda channel, word: said.append(word)):
            remote.heartbeat(Channel(), 0)
        # Alive at the first two looks, ended at the third: one heartbeat, between them.
        self.assertEqual(said, [b""])


class RemoteReportingTests(unittest.TestCase):
    # These in-process controls need neither a fake farm nor a separate process each.
    serial_group = "remote-reporting"

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_a_transport_diagnostic_does_not_consume_replayed_output(self):
        output = BytesIO()
        frames = remote.Frames(self.folder, BytesIO(), output, (), "fake")
        diagnostic = b"Timeout, server fake not responding.\n"
        with contextlib.redirect_stdout(StringIO()) as terminal, contextlib.redirect_stderr(StringIO()) as status:
            frames.take(b"O before the drop\n")
            frames.take(diagnostic)
            frames.take(b"S a status line\n")
            frames.rewind()
            frames.take(b"O before the drop\n")
            frames.take(b"S a status line\n")
            frames.take(b"O first output after the drop\n")
        expected = b"before the drop\n" + diagnostic + b"a status line\nfirst output after the drop\n"
        self.assertEqual(output.getvalue(), expected)
        self.assertEqual(terminal.getvalue(), "before the drop\nfirst output after the drop\n")
        self.assertEqual(status.getvalue(), diagnostic.decode() + "a status line\n")
        self.assertEqual(frames.stray, diagnostic.decode().strip())

    def test_a_group_or_a_log_not_begun_gets_a_heartbeat_that_says_so(self):
        now = [0.0]
        def said(group, *lines):
            with contextlib.redirect_stderr(StringIO()) as error:
                progress = remote.Progress("lane", "fake", group, "its clock", clock=lambda: now[0])
                for line in lines: progress.arrived(line)
                now[0] += remote.PROGRESS_INTERVAL - 1
                progress.beat()
                self.assertEqual(error.getvalue().count("heartbeat"), 0)  # not due yet
                now[0] += 1
                progress.beat()
            return error.getvalue()
        self.assertIn("no line of its log yet", said(()))
        group = said(("member",), b"Taking: not a group's own\n")
        self.assertIn("no member starts without an end report", group)
        self.assertNotIn("clock", group)
        self.assertNotIn("grew", group)

    def test_a_group_heartbeat_counts_received_ends_without_repeating_details_or_replays(self):
        now = [0.0]
        progress = remote.Progress("group", "fake", ("ended", "omitted", "active"), "its clock",
                                   clock=lambda: now[0])
        frames = remote.Frames(self.folder, BytesIO(), BytesIO(), (), "fake", progress)
        reports = (b"O NOT SELECTED omitted\n", b"O RUN ended\n",
                   b"O FAIL ended (3s, status 1): /private/member.log\n", b"O RUN active\n",
                   b'M {"member":"active","stage":"Testing","device":"iPad-Pro-11"}\n')
        with contextlib.redirect_stderr(StringIO()) as error:
            for line in reports: frames.take(line)
            now[0] += remote.PROGRESS_INTERVAL
            progress.beat()
            frames.rewind()
            for line in reports: frames.take(line)
            frames.take(b"O PASS undeclared (2s, status 0): /private/other.log\n")
            frames.take(b'M {"member":"ended","stage":"Testing","device":"iPhone-17-Pro"}\n')
            frames.take(b'M {"member":"active","stage":"Testing","device":"private-identifier"}\n')
            now[0] += remote.PROGRESS_INTERVAL
            progress.beat()
        relay, first, second = error.getvalue().splitlines()
        self.assertTrue(relay.endswith("active: Testing: iPad-Pro-11"), relay)
        self.assertIn("member end reports: 2 of 3, latest ended (fail, 5m 00s ago)", first)
        self.assertIn("member end reports: 2 of 3, latest ended (fail, 10m 00s ago)", second)
        self.assertIn("members reported started, with no end yet: active "
                      "(10m 00s ago; last stage Testing: iPad-Pro-11, 10m 00s ago)", second)
        self.assertNotIn("/private/", error.getvalue())

    def test_a_direct_heartbeat_before_log_output_reports_only_observed_wait_and_admission(self):
        now = [0.0]
        progress = remote.Progress("lane", "fake", (), "its clock", clock=lambda: now[0])
        frames = remote.Frames(self.folder, BytesIO(), BytesIO(), (), "fake", progress)
        waiting = b'W {"kind":"admission","reason":"a reason kept in the wait record"}\n'
        admitted = b'W {"kind":null,"admitted":true}\n'
        with contextlib.redirect_stderr(StringIO()) as error:
            frames.take(waiting)
            frames.take(b'W {"progress":[]}\n')
            now[0] += remote.PROGRESS_INTERVAL
            progress.beat()
            frames.take(admitted)
            now[0] += remote.PROGRESS_INTERVAL - 1
            frames.rewind()
            for line in (waiting, b'W {"progress":[]}\n', admitted): frames.take(line)
            now[0] += 1
            progress.beat()
            frames.take(b'W null\n')
            now[0] += remote.PROGRESS_INTERVAL
            progress.beat()
        waiting_beat, admitted_beat, cleared_beat = error.getvalue().splitlines()
        self.assertIn("no line of its log yet; receiver reported a wait for admission 5m 00s ago", waiting_beat)
        self.assertIn("no line of its log yet; receiver reported admission 5m 00s ago", admitted_beat)
        self.assertNotIn("a reason kept in the wait record", error.getvalue())
        self.assertNotIn("receiver reported", cleared_beat)
        self.assertEqual(frames.log.getvalue(), b"")

    def test_a_series_may_run_unattended_for_its_scaled_limit(self):
        # qk run limits a --repeat series to N times its lane's timeout, on any Mac, so a dropped connection must
        # not end it sooner. The control: a run with no series keeps the lane's own bound.
        config = {"lanes": {"tests": {"command": ["x"], "timeout": 100}}}
        seconds = lambda *arguments: remote.detached_seconds(config, "tests", ["run", "tests", *arguments])
        self.assertEqual(seconds(), 100 + remote.UNATTENDED_WAIT)
        self.assertEqual(seconds("--", "--repeat", "3"), 300 + remote.UNATTENDED_WAIT)

    def test_an_explicit_admission_wait_counts_after_the_checkout_wait_in_the_detached_bound(self):
        work = ["admit", "--timeout", "7000", "--time-limit", "100", "--", "true"]
        self.assertEqual(remote.detached_seconds({}, None, work, checkout_wait=5), 5 + 7000 + 100 + 300)
        work = ["admit", "--", "command", "--timeout", "7000"]
        self.assertEqual(remote.detached_seconds({}, None, work), processes.DEFAULT_LIMIT + remote.UNATTENDED_WAIT)

    def test_elapsed_work_heartbeat_reports_only_recent_observations_on_the_original_connection(self):
        now = [0.0]
        progress = remote.Progress("lane", "fake", (), "its clock", clock=lambda: now[0])
        frames = remote.Frames(self.folder, BytesIO(), BytesIO(), (), "fake", progress)
        sample = b'W {"workObservation":{"lane":"lane","elapsedSeconds":60}}\n'
        wrong = b'W {"workObservation":{"lane":"provision","elapsedSeconds":120}}\n'
        next_sample = b'W {"workObservation":{"lane":"lane","elapsedSeconds":90}}\n'
        with contextlib.redirect_stderr(StringIO()) as error:
            now[0] = remote.PROGRESS_INTERVAL - 4
            for frame in (sample, wrong): frames.take(frame)
            now[0] += 4
            progress.beat()
            now[0] += remote.PROGRESS_INTERVAL
            frames.take(sample)  # A repeated bucket cannot renew its age.
            progress.beat()
            frames.rewind()
            for frame in (sample, wrong, sample, next_sample): frames.take(frame)
            now[0] += remote.PROGRESS_INTERVAL
            progress.beat()
        observed, stale, replayed = error.getvalue().splitlines()
        self.assertIn("last receiver observation (heard 4s ago): at least 1m 00s of lane work had elapsed", observed)
        self.assertNotIn("receiver observation", stale)
        self.assertNotIn("receiver observation", replayed)
        self.assertIsNone(progress.work_observation)

    def test_the_clock_line_names_a_lanes_timeout_and_only_a_stated_test_allowance(self):
        command = ["python3", "scripts/qk", "simulator-tests", "--scheme", "A",
                   "--runtime", "iOS-27-2", "--device", "iPhone-17-Pro"]
        lanes = {"plain": {"command": ["sh", "scripts/test-ios.sh", "simulator-tests"], "timeout": 12300},
                 "pool": {"command": command, "timeout": 900},
                 "set": {"command": [*command, "--test-allowance", "45"]},
                 "forwarded": {"command": [*command, "--"]},
                 "malformed": {"command": {"launcher": "queuekeeper"}}}
        said = lambda lane, *arguments: remote.clock_line({"lanes": lanes}, lane, arguments)
        self.assertIn("its timeout is 12300s;", said("plain"))
        self.assertNotIn("allowance", said("plain"))
        self.assertNotIn("allowance", said("malformed"))
        self.assertIn("its timeout is 900s and the default test allowance is set to 600s;", said("pool"))
        self.assertIn(f"its timeout is {processes.DEFAULT_LIMIT:g}s and the default test allowance is set to 45s;", said("set"))
        self.assertIn("its timeout is 2700s and the default test allowance is set to 30s;",
                      said("pool", "--repeat", "3", "--test-allowance=30"))
        self.assertIn(f"its timeout is {processes.DEFAULT_LIMIT:g}s and the default test allowance is set to 30s;",
                      said("set", "--test-allowance", "30"))
        self.assertIn("the default test allowance is set to 600s;",
                      said("forwarded", "--test-allowance", "30"))
        self.assertNotIn("allowance", said("pool", "--build-only"))
        self.assertNotIn("allowance", said("forwarded", "-test-timeouts-enabled", "NO"))
        self.assertNotIn("allowance", said("forwarded", "-default-test-execution-time-allowance", "30"))
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            self.assertIn("its timeout is 900s;", said("pool", "--test-allowance"))
            self.assertIn(f"its timeout is {processes.DEFAULT_LIMIT:g}s;", said("forwarded", "--repeat", "invalid"))
        self.assertEqual(output.getvalue() + error.getvalue(), "")
        with patch.object(plugins, "TEST_ALLOWANCE", [lambda words: 90 if words == command[3:] + ["--flag"] else None]):
            self.assertIn("the default test allowance is set to 90s;", said("pool", "--flag"))

    def test_the_clock_line_names_a_declared_allowance_and_the_slowest_measured_step(self):
        lanes = {"script": {"command": ["sh", "scripts/test-ios.sh"], "timeout": 12300, "testAllowance": 600}}
        with patch.object(plugins, "LANE_TEST_ALLOWANCE", []):
            said = remote.clock_line({"lanes": lanes}, "script")
            self.assertIn("its timeout is 12300s and its declared test allowance is 600s;", said)
            self.assertNotIn("slowest", said)
            said = remote.clock_line({"lanes": lanes}, "script", slowest={"seconds": 812, "samples": 7})
            self.assertIn("names a quiet interval longer than its slowest measured step, 13m 32s over its last 7 "
                          "passing runs there", said)
        with patch.object(plugins, "LANE_TEST_ALLOWANCE", [lambda words, extra: 45]):
            self.assertIn("the default test allowance is set to 45s;", remote.clock_line({"lanes": lanes}, "script"))
            self.assertNotIn("declared", remote.clock_line({"lanes": lanes}, "script"))


    def test_a_quiet_past_the_slowest_measured_step_is_named_and_a_long_working_step_is_not(self):
        now = [0.0]
        slowest = {"seconds": 600, "samples": 5}
        def run(*steps, lost=False):
            """steps: (seconds to wait, a line or None), then a heartbeat after each wait."""
            progress = remote.Progress("lane", "mini", (), "its clock", clock=lambda: now[0], slowest=slowest)
            with contextlib.redirect_stderr(StringIO()) as error:
                progress.arrived(b"heavy: admitted\n")
                if lost: progress.disconnected()
                for wait, line in steps:
                    now[0] += wait
                    if line is not None: progress.arrived(line)
                    progress.beat()
            return progress, [said for said in error.getvalue().splitlines() if "heartbeat" in said]
        progress, beats = run((300, b"TOOK iPhone-17-Pro\n"), (300, None), (300, b"PASS iPhone-17-Pro\n"),
                              (300, None), (299, b"Testing: iPad-Pro-11-inch\n"))
        self.assertTrue(beats)
        self.assertFalse([said for said in beats if "stalled" in said], beats)  # slow, working, within its step
        self.assertEqual(progress.widest_step(), 600)
        progress, beats = run((300, b"TOOK iPhone-17-Pro\n"), (300, None), (300, None), (300, None))
        self.assertNotIn("stalled", beats[2], "a wait as long as the slowest step is no stall")
        self.assertIn("no progress line for 15m 00s, longer than its slowest measured step of 10m 00s over its last "
                      "5 passing runs on mini, so it may have stalled; nothing here stops it", beats[3])
        quiet = run((300, None), (301, None))[1]
        self.assertIn("no progress line for 10m 01s", quiet[-1], "the wait counts from the log's first line")
        progress, beats = run((300, b"TOOK iPhone-17-Pro\n"), (900, None), lost=True)
        self.assertFalse([said for said in beats if "stalled" in said], beats)
        self.assertIsNone(progress.widest_step(), "a lost connection measures nothing")
        group = remote.Progress("group", "mini", ("member",), "its clock", clock=lambda: now[0], slowest=slowest)
        self.assertIsNone(group.slowest)
        self.assertIsNone(group.widest_step())


    def test_the_clock_line_asks_plugins_which_runner_sets_a_test_allowance(self):
        command, arguments = ["other-runner", "tests"], ("--limit", "45")
        config = {"lanes": {"tests": {"command": command, "timeout": 900}}}
        with patch.object(plugins, "LANE_TEST_ALLOWANCE", []):
            self.assertNotIn("allowance", remote.clock_line(config, "tests", arguments))

        def allowance(words, extra):
            self.assertEqual(words, command)
            self.assertEqual(extra, arguments)
            return 45

        with patch.object(plugins, "LANE_TEST_ALLOWANCE", [allowance]):
            self.assertIn("its timeout is 900s and the default test allowance is set to 45s;",
                          remote.clock_line(config, "tests", arguments))

    def test_progress_output_is_bounded_and_counts_for_no_reader_of_a_log(self):
        with patch.object(remote, "PROGRESS_LINES", 3), contextlib.redirect_stderr(StringIO()) as error:
            progress = remote.Progress("lane", "fake", (), "its clock")
            for index in range(10): progress.arrived(f"Testing: {index} ".encode() + b"x" * 2000 + b"\n")
        lines = error.getvalue().splitlines()
        # The clock, three lines, and the one that says they stop.
        self.assertEqual(len(lines), 5, lines)
        self.assertIn("3 progress lines shown", lines[-1])
        self.assertTrue(all(len(line) < remote.PROGRESS_WIDTH + 60 for line in lines), lines)
        self.assertEqual(progress.last[0][:10], "Testing: 9")
        for text, shown in [(b"Passed: iPad: Executed 7 tests, 2 skipped", "Passed: iPad: executed 7 tests, 2 skipped"),
                            (b"Passed: Test run with 3 tests in 1 suite passed", "Passed: test run with 3 tests in 1 suite passed"),
                            # The whole of a line whose form still counts is cut to its first word.
                            (b"Failed: a ... skipped 'Unmeasured: the host'", "Failed:"),
                            (b"Unmeasured: the screen is locked", "Unmeasured: the screen is locked"),
                            (b"Testing: \x1b[1mbold\r", "Testing:  [1mbold")]:
            with self.subTest(text):
                self.assertEqual(remote.progress_text(text), shown)
                self.assertIsNone(lane_results.counted(shown))
                self.assertEqual(lane_results.unmeasured_tests(shown), [])
        # The queue's reader of a gate's parts ignores these lines beside the lines it counts.
        table = "== left: PASS (2 tests, 1.5s)\n"
        for line in ["remote: heartbeat 2026-11-09T06:19:31Z: gate on fake, 5m 00s in: its log grew by 1 line, the latest 1s ago",
                     "remote: progress 2026-11-09T06:19:31Z: Testing: iPad"]:
            self.assertEqual(budgets.parts(f"{line}\n{table}{line}\n"), budgets.parts(table))

    def test_a_closed_stderr_ends_the_progress_lines_and_not_the_run(self):
        class Closed:
            def write(self, text): raise BrokenPipeError
            def flush(self): pass
        with contextlib.redirect_stderr(Closed()):
            progress = remote.Progress("lane", "fake", (), "its clock")
            progress.arrived(b"Testing: iPad\n")
            progress.arrived(b"Testing: iPhone\n")
        self.assertTrue(progress.closed)
        self.assertEqual(progress.lines, 2)

    def test_a_dispatch_stopped_before_its_work_began_is_no_pass(self):
        # A bound that passed once the provision lane had passed and before the work began left the lane's 0 as
        # the run's status under load (#317); such a run is 1, as one stopped before any command is.
        for result, status in [({"stage": "provision", "exitStatus": 0, "stopped": True}, 1),
                               ({"exitStatus": None, "stopped": True}, 1),
                               ({"stage": "provision", "exitStatus": -15, "stopped": True}, 143),
                               ({"stage": "work", "exitStatus": -15, "stopped": True}, 143),
                               ({"stage": "work", "exitStatus": 3, "stopped": False}, 3),
                               # The work's own pass stands, with a stop that came as it ended too.
                               ({"stage": "work", "exitStatus": 0, "stopped": True}, 0),
                               ({"stage": "work", "exitStatus": 0, "stopped": False}, 0)]:
            with self.subTest(result):
                self.assertEqual(remote.exit_status(result), status)

    def test_what_a_connection_s_end_means_turns_on_the_journal_and_the_dispatcher_having_heard_the_run(self):
        def reset():
            offload_host._stop.clear()
            offload_host._stop_details.clear()
            offload_host._attached.clear()
            offload_host._received.clear()
            offload_host._detached_at = None
        self.addCleanup(reset)
        journal = object()
        for held, attached, received, stopped, detached in [(None, True, False, True, False),
                                                            (journal, False, False, True, False),
                                                            (journal, True, False, False, True),
                                                            (journal, True, True, False, False)]:
            with self.subTest(held=held, attached=attached, received=received), \
                    patch.object(offload_host, "_journal", held):
                reset()
                if attached: offload_host._attached.set()
                if received: offload_host._received.set()
                offload_host.connection_ended()
                self.assertEqual(offload_host._stop.is_set(), stopped)
                self.assertEqual(offload_host._detached_at is not None, detached)
                self.assertEqual(offload_host._stop_details.get("reason"),
                                 "the dispatch connection ended" if stopped else None)

    def test_a_signal_followed_by_a_disconnect_keeps_the_signal_as_the_first_observed_stop(self):
        self.addCleanup(offload_host._stop.clear)
        self.addCleanup(offload_host._stop_details.clear)
        offload_host.stop_signal(signal.SIGTERM, None)
        offload_host.connection_ended()
        self.assertTrue(offload_host._stop.is_set())
        self.assertEqual(offload_host._stop_details["reason"],
                         "the dispatch host process received SIGTERM (sender unknown)")

    def test_a_lost_run_names_sleep_only_when_this_mac_slept_and_ssh_only_for_its_own_failure(self):
        output = Path("/build/output.log")
        cases = [((255, "Timeout, server fake not responding.", 10.0, 1300.0), "ssh exited 255: Timeout", "slept for 1290 s"),
                 ((255, "Timeout, server fake not responding.", 10.0, 10.0 + remote.SLEEP_NOTED - 0.5), "ssh exited 255:",
                  None),
                 ((255, None, None, 50.0), "(ssh exited 255);", None),
                 ((1, "a line of the shell's", 10.0, 10.0), "(ssh exited 1);", None)]
        for (status, said, before, after), cause, sleep in cases:
            with self.subTest(status=status, said=said, before=before, after=after), \
                    patch.object(remote, "asleep", return_value=after):
                message = remote.lost("fake", status, said, 0, before, output)
            self.assertIn(cause, message)
            self.assertIn("dispatched at 1970-01-01 00:00:00 UTC and lost at ", message)
            self.assertIn("The run is unmeasured", message)
            if sleep: self.assertIn(f"this Mac {sleep} of that", message)
            else: self.assertNotIn("slept", message)
            if status != 255: self.assertNotIn(said, message)

    def test_this_macs_sleep_reads_as_a_difference_that_does_not_run_while_it_is_awake(self):
        first = remote.asleep()
        if first is None: self.skipTest("this system has no pair of clocks that differ by sleep")
        time.sleep(0.2)
        # Awake, the clock that runs through sleep and the one that stops for it keep together, within a tolerance
        # stretched by load for a pause between the two readings. The 0.2 s nap stays fixed: it is no bound.
        self.assertLess(abs(remote.asleep() - first), stretched(0.05))


class RemoteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.home = base / "second-mac-home"
        self.home.mkdir()
        self.tools = tools = base / "bin"
        tools.mkdir()
        for name, text in [("ssh", FAKE_SSH), ("login-shell", FAKE_SHELL)]:
            (tools / name).write_text(text)
            host_isolation.executable(tools / name)
        # Another Mac's Python is this one: Queuekeeper needs 3.14 or newer on every Mac.
        (tools / "python3").symlink_to(sys.executable)
        fake_census(tools)
        git_path = fixture_git_path(tools)
        git_environment = patch.dict(os.environ, {"PATH": git_path})
        git_environment.start()
        self.addCleanup(git_environment.stop)
        self.toolkit = self.make_toolkit(base / "example-project")
        self.project = base / "example"
        self.project.mkdir()
        python = sys.executable
        lanes = {
            "provision": {"command": [python, "-c", "import pathlib; pathlib.Path('.build').mkdir(exist_ok=True); "
                                      "pathlib.Path('.build/provisioned').touch()"]},
            "check": {"command": [python, "-c", "import os, sys; assert os.path.exists('.build/provisioned'); "
                                  "print('Ran', 2 + len(sys.argv) - 1, 'tests'); print(os.environ['DEVELOPER_DIR'] "
                                  "if 'DEVELOPER_DIR' in os.environ else 'no developer dir')"],
                      "resource": "heavy", "minimumTests": 2},
            "fail": {"command": [python, "-c", "print('Ran 1 tests'); raise SystemExit(3)"]},
            # A lane whose script admits each of its parts itself, which qk run runs where it starts, unadmitted.
            "own": {"resource": "self", "command": [python, "-c", "print('Ran 1 tests')"]},
            # Outlives the test that stops it, however slowly the host runs it.
            "slow": {"command": [python, "-c", "import os, pathlib, time; "
                                 f"pathlib.Path('.build/slow.pid').write_text(str(os.getpid())); time.sleep({stretched(60)})"],
                     "resource": "heavy"},
            "screen": {"command": [python, "-c", "pass"], "resource": "heavy", "foreground": True},
            # Prints what a project's iOS lane prints, then waits for the test to release it: writing a line every
            # moment with the argument `growing`, and nothing more without it (#320).
            "narrated": {"command": [python, "-c", "import pathlib, sys, time\n"
                                     f"release = pathlib.Path({str(base / 'narrated-release')!r})\n"
                                     "for line in ['Taking: a iPhone member', 'TOOK iPhone-17-Pro (ABC), erased', "
                                     "'an ordinary line', 'Passed: iPhone-17-Pro, narrated: Executed 6 tests', "
                                     "'Testing: iPad-Pro-11, narrated (DEF)']:\n"
                                     "    print(line, flush=True)\n"
                                     f"deadline = time.monotonic() + {stretched(60)}\n"
                                     "while not release.exists() and time.monotonic() < deadline:\n"
                                     "    if 'growing' in sys.argv[1:]: print('still at it', flush=True)\n"
                                     "    time.sleep(0.05)\n"
                                     "raise SystemExit(0 if release.exists() else 9)"],
                         "resource": "heavy", "timeout": 1234},
            "narrated-pair": {"parallel": ["left", "narrated"], "jobs": 1, "resource": "heavy"},
            "transcripts": {"command": [python, "-c", "import pathlib, sys\nif 'skip' not in sys.argv[1:]:\n"
                                        "    folder = pathlib.Path('.build/queuekeeper/transcripts/results/session-1')\n"
                                        "    folder.mkdir(parents=True, exist_ok=True)\n"
                                        "    (folder / 'transcript.txt').write_text('VO: Next Page')\n"
                                        "print('Ran 1 tests')"], "resource": "heavy", "minimumTests": 1},
            # Writes where qk run says its results/ is, and says where that is.
            "noted": {"command": [python, "-c", "import os, pathlib; folder = pathlib.Path(os.environ['QUEUEKEEPER_RESULTS_DIR']); "
                                  "print('results in', folder); (folder / 'note.txt').write_text('noted'); "
                                  "print('Ran 1 tests')"], "resource": "heavy", "minimumTests": 1},
            # Leaves a record as `qk results keep` writes one, by a lane that runs xcodebuild itself (#260).
            "kept-tests": {"command": [python, "-c", "import json, os, pathlib; "
                                       "folder = pathlib.Path(os.environ['QUEUEKEEPER_RESULTS_DIR']) / 'simulator-tests'; folder.mkdir(); "
                                       "(folder / 'iPhone.json').write_text(json.dumps({'run': 'iPhone', 'keptBy': 'qk results keep', "
                                       "'status': 0, 'bundleUnread': None, 'tests': [{'test': 'T/a()', 'outcome': 'passed', "
                                       "'seconds': 0.5, 'activities': [{'title': 'Files Recents loaded after 0 s', 'seconds': 0}]}]}))"],
                           "resource": "heavy"},
            "notes": {"parallel": ["noted", "left"], "resource": "heavy"},
            # Runs noted inside itself, as a gate's script runs its suites with `qk run --here suites` (#218).
            # A shell, as the gate's script is, keeps the admission's descriptor open for the nested run.
            "nesting": {"command": ["sh", "-c", '"$0" "$QUEUEKEEPER_ROOT/bin/qk" --project . run --here noted',
                                    python], "resource": "heavy"},
            # Outlives any test that holds it, which stops it: on a loaded Mac a test that expected a
            # 60 s lane to be running found it ended (#111).
            # Unadmitted, so that only the checkout's slot lock accounts for its run there.
            "linger": {"command": [python, "-c", "import os, pathlib, time; "
                                   "pathlib.Path('.build/linger.pid').write_text(str(os.getpid())); time.sleep(3600)"],
                       "resource": "self"},
            # Waits to be stopped, under admission, past any test that stops it.
            "resident": {"command": [python, "-c", "import os, pathlib, time; "
                                     "pathlib.Path('.build/resident.pid').write_text(str(os.getpid())); time.sleep(3600)"],
                         "resource": "heavy"},
            "outlast": {"command": [python, "-c", OUTLAST, "0"], "resource": "self", "minimumTests": 2},
            "outlast-failing": {"command": [python, "-c", OUTLAST, "5"], "resource": "self", "minimumTests": 2},
            # Hangs past its own timeout once its connection is lost, as a wedged test does.
            "outlast-overdue": {"command": [python, "-c", "import os, pathlib, time; "
                                            "part = pathlib.Path('.build/outlast.part'); part.parent.mkdir(exist_ok=True); "
                                            "part.write_text(str(os.getpid())); part.rename('.build/outlast.pid'); "
                                            "time.sleep(600)"], "resource": "self", "timeout": 3},
            "gate": {"command": [python, "-c", "import os; print('Ran 2 tests in', os.getcwd())"],
                     "resource": "heavy", "minimumTests": 2},
            # A gate that runs the project's suites side by side: a Mac's work, every guaranteed slot of it.
            "suites": {"command": [python, "-c", "import os; print('Ran 2 tests in', os.getcwd())"],
                       "resource": "heavy", "minimumTests": 2, "wholeHost": True},
            "failing": {"command": [python, "-c", "print('Ran 2 tests'); raise SystemExit(5)"],
                        "resource": "heavy", "minimumTests": 2},
            "build": {"command": [python, "-c", "print('Ran 1 tests')"], "resource": "heavy",
                      "here": "its goldens come from this Mac's GPU"},
            # Stays here because one of its lanes does.
            "local-pair": {"parallel": ["left", "build"], "resource": "heavy"},
            # Lane groups and their lanes: right's count names a skip, overdue outlasts its timeout,
            # and napper and dozer say they have started, then wait to be stopped.
            "left": {"command": [python, "-c", "print('Ran 2 tests')"], "resource": "heavy", "minimumTests": 2},
            "right": {"command": [python, "-c", "print('Ran 3 tests\\n\\nOK (skipped=1)')"], "resource": "heavy"},
            "broken": {"command": [python, "-c", "print('Ran 1 tests'); raise SystemExit(5)"], "resource": "heavy"},
            "overdue": {"command": [python, "-c", "import time; print('waiting', flush=True); time.sleep(300)"],
                        "timeout": 1},
            "napper": {"command": [python, "-c", NAP, "napper"]},
            "dozer": {"command": [python, "-c", NAP, "dozer"]},
            # first holds .build/first.running while it runs, and second says whether it found it.
            "first": {"command": [python, "-c", "import pathlib, time; running = pathlib.Path('.build/first.running'); "
                                  "running.touch(); time.sleep(0.5); running.unlink(); print('Ran 1 tests')"]},
            "second": {"command": [python, "-c", "import pathlib; print('first running:', "
                                   "pathlib.Path('.build/first.running').exists()); print('Ran 1 tests')"]},
            "turns": {"parallel": ["first", "second"], "resource": "heavy"},
            # Imports a module of the project's, as a project's scripts/qk imports scripts/_engineering.py,
            # and says where its Python writes bytecode: aside, in the cache the dispatch names, or beside the source.
            # With no cache named, force adjacent caching so the dirty-checkout negative control also exercises its
            # intended path on Apple's system Python (#368).
            "imports": {"command": [python, "-c", "import os, sys; "
                                    "sys.pycache_prefix = sys.pycache_prefix if os.environ.get('PYTHONPYCACHEPREFIX') else None; "
                                    "sys.path.insert(0, 'scripts'); import helper; "
                                    "print('bytecode', 'off' if sys.dont_write_bytecode else "
                                    "'aside in ' + sys.pycache_prefix if sys.pycache_prefix else 'on'); "
                                    "print('Ran 1 tests')"]},
            "pair": {"parallel": ["left", "right"], "resource": "heavy"},
            "mixed": {"parallel": ["left", "broken", "overdue"], "resource": "heavy"},
            "stalled": {"parallel": ["napper", "dozer"], "resource": "heavy"},
            # Asks for a credential only through the store helper, never this Mac's keychain.
            "helpers": {"command": [python, "-c", "import os, subprocess; "
                "env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}; "
                "helpers = subprocess.run(['git', 'config', '--get-all', 'credential.helper'], capture_output=True, "
                "text=True, env=env).stdout.splitlines(); print('helpers', helpers); "
                "fill = subprocess.run(['git', 'credential', 'fill'], input='protocol=https\\nhost=example.invalid\\n\\n', "
                "capture_output=True, text=True, env=env).stdout if helpers[-1:] and 'store' in helpers[-1] else ''; "
                "print([line for line in fill.splitlines() if line.startswith('username=')])"]},
        }
        (self.project / "queuekeeper.json").write_text(json.dumps(
            {"schemaVersion": 1, "name": "Example", "plugins": ["queuekeeper_apple"], "lanes": lanes}, indent=2))
        (self.project / ".gitignore").write_text(".build/\n")
        # A directory of the checkout's own, for a command that runs in one.
        (self.project / "pkg").mkdir()
        (self.project / "pkg/README.md").write_text("a package\n")
        git(base, "init", "-q", str(self.project))
        self.commit = commit_all(self.project)
        # Each Mac's device record, where a restart does not empty it, which the record requires.
        records = durable_scratch()
        self.addCleanup(records.cleanup)
        self.record_here = Path(records.name) / "here" / "device-handoff.json"
        self.record_there = Path(records.name) / "there" / "device-handoff.json"
        # Another Mac's ssh port, which the check before each dispatch connects to. The kernel
        # completes each connection into the backlog, so nothing needs to accept it.
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(128)
        self.addCleanup(self.listener.close)
        self.environment = patch.dict(os.environ, {
            "FAKE_PORT": str(self.listener.getsockname()[1]),
            "PATH": f"{tools}{os.pathsep}{git_path}", "FAKE_HOME": str(self.home),
            "FAKE_SHELL": str(tools / "login-shell"), "HEAVY_SLOT_DIR": str(base / "slots"),
            "QUEUEKEEPER_GATE_LOCK_FILE": str(base / "gate"), "HEAVY_POLL_SECONDS": "0.01",
            # The Macs have spare capacity by their CPU whatever this Mac's real reading, so that queuekeeper's choice of a
            # Mac is the test's to set: FAKE_BUSY_LIMIT loads another Mac, HEAVY_BUSY_LIMIT this Mac (#168, #200).
            # Of Macs with spare capacity the one with the most headroom under its own limit takes the work
            # (vocaro/queuekeeper#211), and both Macs here read one real CPU, so another Mac's limit is the higher by
            # more than any reading: it is the choice while it has room, as a Mac added to a farm is at equal load.
            "HEAVY_BUSY_LIMIT": "1000", "FAKE_BUSY_LIMIT": "2000",
            "FAKE_SLOTS": str(base / "second-mac-slots"), "FAKE_GATE": str(base / "second-mac-gate"),
            "FAKE_TMPDIR": str(base / "second-mac-tmp"), devices.OVERRIDE: str(self.record_here),
            "FAKE_DEVICE_RECORD": str(self.record_there),
            # Each Mac's screens read unlocked from a recording, never the real screen, unless a test locks one.
            offload_host.SCREEN_RECORDING: str(SCREENS / "this-mac-unlocked.plist"),
            "FAKE_SCREEN_IOREG": str(SCREENS / "second-mac-unlocked.plist")})
        (base / "second-mac-tmp").mkdir()
        # Each Mac's heavy-work queue keeps a CPU sample old enough to read against, as a Mac in use does, so that its
        # first reading does not sample the CPU for BUSY_QUICK seconds of its own (vocaro/queuekeeper#257). The
        # readings still come from the real CPU, between this sample and each reading. The kernel moves its tick counts
        # only every so often, and a reading against counts that have not moved yet is unread, which would put the Mac
        # behind those read (remote.most_headroom), so the sample waits until they have.
        ticks = offload_host.cpu_ticks()
        if ticks is not None:
            for slots in (base / "slots", base / "second-mac-slots"):
                slots.mkdir()
                (slots / resources.CPU_SAMPLES).write_text(
                    json.dumps([[round(time.time() - resources.BUSY_WINDOW, 3), *ticks]]))
            self.assertTrue(waiting.wait_until(lambda: offload_host.cpu_ticks() != ticks, stall=5, interval=0.02))
        self.environment.start()
        # The farm of this test's namespace has one Mac, the fake one.
        farm_fixture.write("fake")
        # Python writes bytecode, as it does for a session that sets no PYTHONDONTWRITEBYTECODE and in
        # another Mac's login shell, which never has this Mac's environment.
        os.environ.pop("PYTHONDONTWRITEBYTECODE", None)
        # A dispatch names the cache of the Mac that runs it (offload_host.bytecode_aside), which a gate run on a farm
        # Mac inherits; this test's Macs name their own.
        os.environ.pop("PYTHONPYCACHEPREFIX", None)
        # Nor does this process find bytecode in it, where the children it starts no longer write any.
        prefix = patch.object(sys, "pycache_prefix", None)
        prefix.start()
        self.addCleanup(prefix.stop)
        # No session holds a device unless a test names one.
        for name in (devices.OWNER, "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"):
            os.environ.pop(name, None)
        os.environ.pop("QUEUEKEEPER_RESOURCE_TOKEN", None)
        os.environ.pop("DEVELOPER_DIR", None)
        # A run on the real Mac of the farm hands its git the credential file through these.
        for key in [key for key in os.environ if key.startswith("GIT_CONFIG_") and key != "GIT_CONFIG_GLOBAL"]:
            del os.environ[key]
        self.patches = [patch.object(remote, "TOOLKIT_ROOT", self.toolkit),
                        patch.object(remote, "developer_directory", return_value=None)]
        for item in self.patches: item.start()

    def tearDown(self):
        for item in self.patches: item.stop()
        self.environment.stop()
        self.temp.cleanup()

    def make_toolkit(self, root):
        """A committed copy of this toolkit, as another Mac receives it. Its origin is the toolkit's
        upstream URL, which Git on the Macs reads as the copy itself, so no test fetches the network."""
        for part in ["bin", "scripts", "src/python", "plugins"]:
            shutil.copytree(config.TOOLKIT_ROOT / part, root / part, ignore=shutil.ignore_patterns("__pycache__", "build", "*.egg-info"))
        shutil.copyfile(config.TOOLKIT_ROOT / "queuekeeper-workspace.json", root / "queuekeeper-workspace.json")
        # A busy holder lasts until the test releases it, so this is a deliberate refusal interval, not a bound on
        # a stall. At a saturated CPU, stretching it made each busy offer wait 24 s (vocaro/queuekeeper#493).
        # Tests that release a holder during admission explicitly give that offer a wait that outlives the test.
        self.free_wait = free_wait(root, FARM_FREE_WAIT)
        # Its .gitignore keeps out the bytecode that running it writes beside its source.
        shutil.copyfile(config.TOOLKIT_ROOT / ".gitignore", root / ".gitignore")
        (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "example-project", "plugins": ["queuekeeper_apple"]}))
        subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
        # The fixture can be removed as soon as its first commit returns. A detached repack can race that cleanup.
        git(root, "config", "maintenance.auto", "false")
        # These fresh fixture blobs are short-lived. Skip loose-object compression while staging them.
        git(root, "-c", "core.looseCompression=0", "add", "-A")
        commit_staged(root)
        git(root, "remote", "add", "origin", remote.UPSTREAM)
        # Here in the copy's own configuration, and there in another Mac's home's.
        git(root, "config", f"url.{root}.insteadOf", remote.UPSTREAM)
        (self.home / ".gitconfig").write_text(f'[url "{root}"]\n\tinsteadOf = {remote.UPSTREAM}\n')
        return root

    def test_a_toolkit_origin_naming_a_path_here_is_refused_before_anything_is_sent(self):
        settings = json.loads((self.toolkit / "queuekeeper.json").read_text())
        settings["lanes"] = {"check": {"command": [sys.executable, "-c", "print('Ran 1 tests')"], "minimumTests": 1,
                                       "resource": "heavy"}}
        (self.toolkit / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.toolkit)
        # A clone of a checkout here, as QUEUEKEEPER_ROOT may name: its origin is that checkout's path.
        clone = Path(self.temp.name) / "clone/example-project"
        subprocess.run(["git", "clone", "-q", str(self.toolkit), str(clone)], check=True)
        for url, upstream in [(str(self.toolkit), remote.UPSTREAM), (f"file://{self.toolkit}", remote.UPSTREAM),
                              ("../../example-project", remote.UPSTREAM)]:
            with self.subTest(url=url):
                git(clone, "remote", "set-url", "origin", url)
                with patch.object(remote, "TOOLKIT_ROOT", clone), contextlib.redirect_stdout(StringIO()), \
                        contextlib.redirect_stderr(StringIO()) as error:
                    status = cli.main(["--project", str(clone), "remote", "run", "check"])
                self.assertNotEqual(status, 0)
                said = " ".join(error.getvalue().split())
                self.assertIn(f"origin is {url}, a path on this Mac", said)
                self.assertIn(f"remote set-url origin {upstream}`", said)
                # Nothing reached another Mac, so its shared origin is as it was: never written.
                self.assertFalse((self.home / remote.ROOT / "repositories").exists())
        # A checkout whose own origin is another path, or none, is pointed at the upstream.
        bare = Path(self.temp.name) / "bare.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(clone), str(bare)], check=True)
        git(clone, "remote", "set-url", "origin", str(bare))
        with self.assertRaisesRegex(RuntimeError, f"set-url origin {re.escape(remote.UPSTREAM)}`"):
            remote.origin(clone)
        # The positive control: a checkout's network origin is named in the fix, and URLs pass.
        git(bare, "config", "remote.origin.url", "https://example.com/fork/example-project.git")
        with self.assertRaisesRegex(RuntimeError, "set-url origin https://example.com/fork/example-project.git`"):
            remote.origin(clone)
        for url, sent in [(remote.UPSTREAM, remote.UPSTREAM),
                          ("git@github.com:vocaro/queuekeeper.git", remote.UPSTREAM),
                          ("ssh://git@github.com/vocaro/queuekeeper.git",
                           "ssh://git@github.com/vocaro/queuekeeper.git"),
                          ("worker:repositories/example-project.git", "worker:repositories/example-project.git")]:
            git(clone, "remote", "set-url", "origin", url)
            self.assertEqual(remote.origin(clone), sent)

    def test_declined_dispatches_reuse_the_hosts_original_arrival_after_a_busy_checkout(self):
        release = self.hold_slot(1)
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        sent, arrivals = {}, []
        def dispatch():
            return remote.execute(self.project, settings, "fake", ["run", "--here", "--if-free", "check"],
                                  lane="check", sent=sent, decline=True, slot=1, slot_wait=0)
        with contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()):
            for age in [60, 1, 0]:
                with resources.request_order(time.time() - age), self.assertRaises(remote.Busy):
                    dispatch()
                arrivals.append(sent["requestStarted"])
                self.assertFalse(self.checkout(1).exists())
                slots = Path(os.environ["FAKE_SLOTS"])
                self.assertFalse((slots / resources.QUEUE).exists())
            self.assertEqual(arrivals, [arrivals[0]] * 3)
            release()
            self.assertEqual(dispatch(), 0)
        self.assertEqual(self.slot_receipt()["result"]["requestStarted"], arrivals[0])

    def test_a_busy_decline_with_the_heartbeat_running_leaves_no_writer_to_finalize(self):
        # historical issue 380: the heartbeat's last word falls after the decline's connection ended, and its writer
        # was finalized with the failed word still buffered, which printed a BrokenPipeError as an ignored exception.
        release = self.hold_slot(1)
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        beating, original = [], remote.heartbeat
        def heartbeat(channel, seconds):
            beating.append(threading.current_thread())
            original(channel, seconds)
        def dispatch():
            return remote.execute(self.project, settings, "fake", ["run", "--here", "--if-free", "check"],
                                  lane="check", sent={}, decline=True, slot=1, slot_wait=0)
        with ignored_exceptions() as ignored, patch.object(remote, "heartbeat", heartbeat), \
                patch.object(remote, "HEARTBEAT_SECONDS", 0.05), \
                contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()):
            for _ in range(3):
                with self.assertRaises(remote.Busy): dispatch()
                # The decline started nothing there.
                self.assertFalse(self.checkout(1).exists())
            for thread in beating: thread.join(stretched(10))
            gc.collect()
            self.assertEqual(ignored, [])
            self.assertTrue(beating and not any(thread.is_alive() for thread in beating))
            # A live eligible offer still runs, with its heartbeat, as before.
            release()
            self.assertEqual(dispatch(), 0)
            for thread in beating: thread.join(stretched(10))
            gc.collect()
        self.assertEqual(ignored, [])
        self.assertTrue((self.checkout(1) / ".build/provisioned").exists())

    def test_a_dispatch_keeps_its_age_for_admission_without_backdating_child_requests(self):
        command = ("import os,sys,time; sys.path.insert(0, os.environ['QUEUEKEEPER_ROOT']+'/src/python'); "
                   "from queuekeeper import resources; "
                   "print('transport-age-absent:', resources.REQUEST_STARTED not in os.environ); "
                   "print('fresh-child-priority:', time.time()-resources.request_started()<30); print('Ran 1 tests')")
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"]["own"]["command"] = [sys.executable, "-c", command]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)
        for name, arguments in [("admit", ["remote", "admit", "--", sys.executable, "-c", command]),
                                ("own", ["remote", "run", "own"])]:
            with self.subTest(name=name), resources.request_order(time.time() - 60):
                status, output, error = self.qk(*arguments)
                self.assertEqual(status, 0, output + error)
                observed = output if name == "admit" else \
                    (self.project / ".build/queuekeeper/remote/own/run.log").read_text()
                self.assertIn("transport-age-absent: True", observed)
                self.assertIn("fresh-child-priority: True", observed)
                result = self.slot_receipt(name)["result"]
                self.assertGreaterEqual(result["started"] - result["requestStarted"], 60)

    def qk(self, *arguments):
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            status = cli.main(["--project", str(self.project), *arguments])
        return status, output.getvalue(), error.getvalue()

    def checkout(self, slot):
        return self.home / remote.ROOT / "checkouts/example" / str(slot) / "example"

    def test_a_scoped_queue_gate_offers_only_to_eligible_macs_and_can_fall_back_here(self):
        (self.project / ".build").mkdir(exist_ok=True)
        (self.project / ".build/provisioned").touch()
        free = {"slots": 1, "slotsMax": 1, "busy": [], "busyLimit": 70, "cpuBusy": 0}
        with farm_fixture.only("occupied-1", "spare", "occupied-2", "new", farm_fixture.mac("paused", state="paused")), \
                patch.dict(os.environ, {remote.QUEUE_GATE: "1"}), \
                patch.object(remote, "reachable") as reachable, \
                patch.object(remote, "capacity_there", return_value=free), \
                patch.object(remote.offload_host, "capacity", return_value={**free, "cpuBusy": 60}), \
                patch.object(remote, "execute", side_effect=remote.Busy("the spare Mac declined it")) as execute:
            status, output, errors = self.qk("run", "--if-free", remote.GATE_OFFER_HOSTS,
                                             '["spare", "paused"]', "check")
        self.assertEqual(status, 0, output + errors)
        reachable.assert_called_once_with("spare")
        self.assertEqual([call.args[2] for call in execute.call_args_list], ["spare"])
        receipt = json.loads((self.project / ".build/queuekeeper/check/source.json").read_text())
        self.assertEqual(receipt["ranOn"], "this Mac")

    def test_a_scoped_queue_gate_cannot_widen_its_offers_when_the_workstation_declines_it(self):
        with farm_fixture.only("occupied-1", "spare", "occupied-2", "new"), \
                patch.dict(os.environ, {remote.QUEUE_GATE: "1"}), \
                patch.object(remote, "here_unfit", return_value="this Mac does not take it"), \
                patch.object(remote, "reachable") as reachable, \
                patch.object(remote, "execute", side_effect=remote.Busy("the spare Mac declined it")):
            status, output, errors = self.qk("run", "--if-free", remote.GATE_OFFER_HOSTS, '["spare"]', "check")
        self.assertEqual(status, resources.BUSY, output + errors)
        reachable.assert_called_once_with("spare")
        self.assertFalse((self.project / ".build/queuekeeper/check/source.json").exists())

    def test_a_remote_xcode_lane_names_only_the_caller_variables_it_did_not_send(self):
        variable = "TEST_RUNNER_QK_CONTROL"
        sentinel = "caller-value-should-stay-here"
        # A real SSH login does not inherit the invoking process's environment, but this stand-in does.
        host_isolation.executable(self.tools / "ssh", FAKE_SSH.replace(
            "exec env -u QUEUEKEEPER_SCREEN_IOREG", f"exec env -u {variable} -u QUEUEKEEPER_SCREEN_IOREG"))
        runner = self.project / "xcodebuild"
        host_isolation.executable(runner, f"#!/bin/sh\nprintf '%s\\n' \"${{{variable}:+has setting}}\"\n")
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"].update({
            "ios": {"command": ["./xcodebuild", "test", "-derivedDataPath", ".build/derived"], "resource": "heavy"},
            "version": {"command": ["./xcodebuild", "-version"], "resource": "heavy"},
            "assigned": {"command": ["/usr/bin/env", f"{variable}=lane-choice", "./xcodebuild", "test",
                                     "-derivedDataPath", ".build/derived"],
                         "resource": "heavy"},
            "apple-and-check": {"parallel": ["ios", "check"]},
        })
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)
        notice = "without sending this Mac's environment variables"
        with patch.dict(os.environ, {variable: sentinel}):
            status, output, error = self.qk("remote", "run", "ios")
            self.assertEqual(status, 0, output + error)
            self.assertEqual(error.count(notice), 1, error)
            self.assertIn(f"{notice} {variable}", error)
            self.assertIn("qk run --here ios", error)
            self.assertNotIn(sentinel, output + error)
            remote_run = self.project / ".build/queuekeeper/remote/ios"
            self.assertNotIn("has setting", (remote_run / "run.log").read_text())
            self.assertNotIn(sentinel, (remote_run / "source.json").read_text())

            for words in [("--here", "ios"), ("ios",)]:
                with self.subTest(words=words), patch.dict(os.environ, {"FAKE_BUSY_LIMIT": "0"}):
                    status, output, error = self.run_here(*words)
                    self.assertEqual(status, 0, output + error)
                    self.assertNotIn(notice, error)
                    self.assertNotIn("remote: sending", error)
                    self.assertIn("has setting", (self.project / ".build/queuekeeper/ios/run.log").read_text())

            for words, expected in [(("assigned",), 0), (("version",), 0), (("apple-and-check", "--", "check"), 0),
                                    (("apple-and-check", "--", "ios"), 1)]:
                with self.subTest(words=words):
                    status, output, error = self.qk("remote", "run", *words)
                    self.assertEqual(status, 0, output + error)
                    self.assertEqual(error.count(notice), expected, error)
        self.assertIn("has setting", (self.project / ".build/queuekeeper/remote/assigned/run.log").read_text())

    def test_a_remote_wrapper_names_its_declared_caller_settings_without_sending_them(self):
        variable = "PROJECT_SIM_RUNTIME"
        sentinel = "caller-runtime-should-stay-here"
        # Model the SSH login boundary, since the fake ssh is a process on this Mac.
        host_isolation.executable(self.tools / "ssh", FAKE_SSH.replace(
            "exec env -u QUEUEKEEPER_SCREEN_IOREG", f"exec env -u {variable} -u QUEUEKEEPER_SCREEN_IOREG"))
        host_isolation.executable(self.project / "wrapper", f"#!/bin/sh\n"
                                  f"if [ -n \"${{{variable}+set}}\" ]; then echo 'has runtime setting'; "
                                  "else echo 'uses default runtime'; fi\n")
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["plugins"] = []
        wrapper = {"command": ["./wrapper"], "environmentInputs": [variable, "QK_EMPTY_SETTING", "QK_NOT_SET"]}
        settings["lanes"].update({
            "purchases": wrapper,
            "failed-build": {**wrapper, "compileFirst": ["/usr/bin/false"]},
            "blocked": {**wrapper, "command": [sys.executable, "-c", "raise SystemExit(75)"]},
            "group": {"parallel": ["purchases", "check", "blocked"]},
        })
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)
        notice = "without sending this Mac's environment variables"
        with patch.object(remote.plugins, "REMOTE_ENVIRONMENT", []), \
                patch.dict(os.environ, {variable: sentinel, "QK_NOT_DECLARED": "unused", "QK_EMPTY_SETTING": ""}):
            os.environ.pop("QK_NOT_SET", None)
            status, output, error = self.qk("remote", "run", "purchases")
            self.assertEqual(status, 0, output + error)
            self.assertEqual(error.count(notice), 1, error)
            self.assertIn(f"{notice} {variable}, QK_EMPTY_SETTING;", error)
            self.assertIn("qk run --here purchases", error)
            self.assertNotIn(sentinel, output + error)
            remote_run = self.project / ".build/queuekeeper/remote/purchases"
            self.assertIn("uses default runtime", (remote_run / "run.log").read_text())
            self.assertNotIn(sentinel, (remote_run / "source.json").read_text())

            for member, expected, warned in [("check", 0, False), ("purchases", 0, True), ("blocked", 75, False)]:
                with self.subTest(member=member):
                    status, output, error = self.qk("remote", "run", "group", "--", member)
                    self.assertEqual(status, expected, output + error)
                    self.assertEqual(notice in error, warned, error)

            status, output, error = self.qk("remote", "run", "failed-build")
            self.assertEqual(status, 1, output + error)
            self.assertEqual(self.slot_receipt("failed-build")["result"]["receipt"]["outcome"], "build-failed")
            self.assertNotIn(notice, error)

            status, output, error = self.run_here("--here", "purchases")
            self.assertEqual(status, 0, output + error)
            self.assertNotIn(notice, error)
            self.assertIn("has runtime setting", (self.project / ".build/queuekeeper/purchases/run.log").read_text())

    def test_a_lane_runs_at_the_commit_on_the_farm_mac_after_its_provision_lane(self):
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), self.commit)
        self.assertTrue((self.checkout(0) / ".build/provisioned").exists())
        results = self.project / ".build/queuekeeper/remote/check"
        self.assertIn("Ran 2 tests", (results / "run.log").read_text())
        receipt = json.loads((results / "source.json").read_text())
        self.assertEqual((receipt["commit"], receipt["host"], receipt["result"]["exitStatus"]), (self.commit, "fake", 0))
        self.assertEqual(receipt["toolkit"], git(self.toolkit, "rev-parse", "HEAD"))
        # Another Mac ran its own admission and wrote its own receipt.
        self.assertEqual(receipt["result"]["receipt"]["project"]["revision"], self.commit)
        self.assertIn(f"check at {self.commit[:12]}", error)
        # The toolkit checkout sits beside the project's, at the dispatched commit.
        kit = self.checkout(0).parent / "example-project"
        self.assertEqual(git(kit, "rev-parse", "HEAD"), git(self.toolkit, "rev-parse", "HEAD"))
        # The pushed refs only carried the commits; the checkouts keep them, and refs name what they hold.
        self.assertEqual(git(self.home / remote.ROOT / "repositories/example.git", "for-each-ref", "--format=%(refname)"),
                         f"{offload_host.CACHE}{self.commit}")
        self.assertEqual(self.qk("remote", "passed", "check")[0], 0)

    def test_receiver_rechecks_lane_toolchain_before_separate_provision(self):
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        wanted = self.home / "required-tool"
        settings["toolchains"] = {"compiler": {"tools": {"demo": {"verify": {"path": str(wanted)}}}}}
        settings["lanes"]["check"]["labels"] = ["compiler"]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)
        # The receiver must fail even when the sending Mac had a successful qualification just before dispatch.
        with patch.object(remote, "toolchain_refusal", return_value=None):
            status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertIn("declared toolchain check failed", error)
        self.assertFalse((self.checkout(0) / ".build/provisioned").exists())
        wanted.touch()
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertTrue((self.checkout(0) / ".build/provisioned").exists())

    def narrated(self, ready, *arguments, lane="narrated"):
        """Dispatch a fixture with frequent heartbeats, releasing it once ready(stderr so far) holds:
        (status, stderr while the lane still ran, the whole stderr). A lane that is never released exits 9."""
        error, during = StringIO(), []
        release = Path(self.temp.name) / "narrated-release"
        def watch():
            deadline = time.monotonic() + stretched(55)
            while time.monotonic() < deadline and not ready(error.getvalue()): time.sleep(0.02)
            during.append(error.getvalue())
            release.touch()
        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        with patch.object(remote, "PROGRESS_INTERVAL", 0.2), contextlib.redirect_stdout(StringIO()), \
                contextlib.redirect_stderr(error):
            status = cli.main(["--project", str(self.project), "remote", "run", lane, *arguments])
        watcher.join()
        return status, during[0], error.getvalue()

    def test_a_lanes_progress_and_a_growing_log_show_while_it_runs_on_the_farm_mac(self):
        status, during, error = self.narrated(lambda said: "Testing: iPad" in said and "its log grew by" in said,
                                              "--", "growing")
        self.assertEqual(status, 0, error)
        # Each while the lane still ran, which only seeing them released, with when each came, in the lane's order.
        stamp = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"
        relayed = re.findall(rf"^remote: progress {stamp}: (.*)$", during, re.M)
        self.assertEqual(relayed, ["Taking: a iPhone member", "TOOK iPhone-17-Pro (ABC), erased",
                                   "Passed: iPhone-17-Pro, narrated: executed 6 tests",
                                   "Testing: iPad-Pro-11, narrated (DEF)"], during)
        self.assertRegex(during, rf"(?m)^remote: clock {stamp}: narrated's log is arriving: its timeout is 1234s; ")
        self.assertRegex(during, rf"(?m)^remote: heartbeat {stamp}: narrated on fake, \S+ in: its log grew by \d+ lines?, "
                                 r"the latest \S+ ago; last progress line \S+ ago: Testing: iPad-Pro-11, narrated \(DEF\)$")
        # What another Mac wrote is kept as it wrote it, and no reader of this output finds a count or a wait in it.
        results = self.project / ".build/queuekeeper/remote/narrated"
        log, output = (results / "run.log").read_text(), (results / "output.log").read_text()
        self.assertIn("Passed: iPhone-17-Pro, narrated: Executed 6 tests", log)
        self.assertEqual(lane_results.counted(log), (6, 0))
        for kind in ("progress", "heartbeat", "clock"): self.assertNotIn(f"remote: {kind} ", log + output)
        self.assertIsNone(lane_results.counted(error), error)
        self.assertEqual(lane_results.unmeasured_tests(error), [])

    def test_a_run_whose_log_stops_growing_claims_no_progress(self):
        # The negative control: the lane runs on, connected, and writes nothing more.
        status, during, error = self.narrated(lambda said: said.count("its log has not grown") >= 3)
        self.assertEqual(status, 0, error)
        beats = re.findall(r"^remote: heartbeat .*$", during, re.M)
        stalled = [index for index, beat in enumerate(beats) if "its log has not grown for" in beat]
        self.assertGreaterEqual(len(stalled), 3, during)
        # Once it stops, every heartbeat says so, and none says the log grew, however long the connection stays open.
        self.assertEqual(stalled, list(range(stalled[0], len(beats))), during)
        for beat in beats[stalled[0]:]:
            self.assertNotIn("grew", beat)
            self.assertIn("last progress line", beat)
            self.assertIn("Testing: iPad-Pro-11", beat)
        # No line of the lane's after the last it wrote, and the ordinary one is not progress.
        relayed = re.findall(r"^remote: progress \S+: (.*)$", during, re.M)
        self.assertEqual(len(relayed), 4, during)
        self.assertNotIn("an ordinary line", during)

    def test_a_group_heartbeat_names_the_running_member_and_its_reported_device_stage(self):
        active = "members reported started, with no end yet: narrated"
        stage = "last stage Testing: iPad-Pro-11"
        status, during, error = self.narrated(lambda said: stage in said, lane="narrated-pair")
        self.assertEqual(status, 0, error)
        self.assertRegex(during, rf"(?m)^remote: heartbeat .* narrated-pair on fake, .*{active} \([^\n]+ ago; "
                                 rf"{stage}, [^\n]+ ago\)$")
        self.assertRegex(during, r"member end reports: 1 of 2, latest left \(pass, [^\n]+ ago\)")
        self.assertRegex(during, r"(?m)^remote: progress \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ: "
                                 r"narrated: Testing: iPad-Pro-11$")
        # Complete logs come back separately. Only the known stage and device kind arrived live.
        self.assertNotIn("(DEF)", during)
        self.assertNotIn("an ordinary line", during)
        self.assertIsNone(lane_results.counted(during))
        files = self.project / ".build/queuekeeper/remote/narrated-pair/lanes"
        self.assertIn("Ran 2 tests", (files / "left.log").read_text())
        self.assertIn("Testing: iPad-Pro-11, narrated (DEF)", (files / "narrated.log").read_text())

    def test_an_independent_lookup_reads_a_remote_direct_stage_by_run_id(self):
        command = [sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project), "run", "--status"]
        lookups = []
        def ready(output):
            if "narrated: Testing: iPad-Pro-11" not in output: return False
            listing = subprocess.run([*command, "narrated-pair"], capture_output=True, text=True)
            lookups.append(listing)
            if (match := re.search(r"run ([0-9a-f]{32})", listing.stdout)) is not None:
                lookups.append(subprocess.run([*command, "--run-id", match[1], "narrated-pair"],
                                              capture_output=True, text=True))
            return True
        status, _, error = self.narrated(ready, lane="narrated-pair")
        self.assertEqual(status, 0, error)
        listing, exact = lookups
        self.assertEqual((listing.returncode, exact.returncode), (0, 0), listing.stderr + exact.stderr)
        self.assertEqual(exact.stdout, listing.stdout)
        self.assertIn("narrated-pair on fake: receiver reported progress", exact.stdout)
        self.assertIn("Last reported stage: narrated: Testing: iPad-Pro-11", exact.stdout)
        self.assertNotIn("(DEF)", exact.stdout)
        self.assertEqual(subprocess.run([*command, "narrated-pair"], capture_output=True).returncode, 1)

    def test_exact_status_ignores_the_overwritten_log_of_overlapping_local_runs(self):
        base = [sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project), "run"]
        release = Path(self.temp.name) / "narrated-release"
        shared_log = self.project / ".build/queuekeeper/narrated/run.log"
        admitted = "narrated on this Mac: admitted (run "
        with contextlib.ExitStack() as stack:
            processes = [stack.enter_context(subprocess.Popen([*base, "--here", "narrated"], stdout=subprocess.PIPE,
                                                               stderr=subprocess.PIPE, text=True)) for _ in range(2)]
            try:
                deadline = time.monotonic() + stretched(25)
                while time.monotonic() < deadline:
                    listing = subprocess.run([*base, "--status", "narrated"], capture_output=True, text=True)
                    if listing.stdout.count(admitted) == 2 and shared_log.is_file():
                        original = shared_log.read_text()
                        if "Testing: iPad-Pro-11" in original: break
                    time.sleep(0.1)
                else:
                    self.fail(listing.stdout + listing.stderr)
                # A fresh write to the shared path is still not evidence about either invocation.
                shared_log.write_text(original + "Testing: iPhone-99, overwritten stage\n")
                ids = re.findall(r"run ([0-9a-f]{32})", listing.stdout)
                self.assertEqual(len(set(ids)), 2)
                for selected in ids:
                    exact = subprocess.run([*base, "--status", "--run-id", selected, "narrated"],
                                           capture_output=True, text=True)
                    self.assertEqual(exact.returncode, 0, exact.stderr)
                    self.assertEqual(exact.stdout.strip(), f"{admitted}{selected})")
            finally:
                release.touch()
                for process in processes:
                    out, error = process.communicate(timeout=stretched(12))
                    self.assertEqual(process.returncode, 0, out + error)

    def test_a_passing_whole_direct_run_records_its_slowest_step_which_the_next_runs_clock_names(self):
        settings = self.project / "queuekeeper.json"
        config = json.loads(settings.read_text())
        config["lanes"]["steps"] = {"command": [sys.executable, "-c", "print('TEST one'); print('PASS one')"],
                                    "timeout": 900, "testAllowance": 600}
        settings.write_text(json.dumps(config))
        commit_all(self.project)
        status, output, error = self.qk("remote", "run", "steps")
        self.assertEqual(status, 0, output + error)
        self.assertIn("its timeout is 900s and its declared test allowance is 600s;", error)
        self.assertNotIn("slowest", error)
        steps = [entry for entry in lane_timing.read() if entry.get("event") == "step"]
        self.assertEqual([(entry["lane"], entry["host"]) for entry in steps], [("steps", "fake")], steps)
        status, output, error = self.qk("remote", "run", "steps", "--", "chosen")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(len([entry for entry in lane_timing.read() if entry.get("event") == "step"]), 1,
                         "a run with arguments measures nothing")
        for _ in range(lane_timing.FEWEST): lane_timing.record_step(steps[0]["project"], "steps", "fake", 75)
        status, output, error = self.qk("remote", "run", "steps")
        self.assertEqual(status, 0, output + error)
        self.assertIn("slowest measured step, 1m 15s over its last 6 passing runs there", error)


    def test_the_remote_clock_reports_the_scaled_limit_and_appended_simulator_allowance(self):
        launcher = self.project / "scripts/qk"
        launcher.parent.mkdir()
        launcher.write_text("print('TEST simulated')\nprint('Repeat series: asked 3 repeats')\n")
        settings = self.project / "queuekeeper.json"
        config = json.loads(settings.read_text())
        config["lanes"]["pool"] = {"command": [sys.executable, "scripts/qk", "simulator-tests", "--scheme", "A",
                                              "--runtime", "iOS-27-2", "--device", "iPhone-17-Pro"],
                                   "timeout": 900}
        settings.write_text(json.dumps(config))
        commit_all(self.project)
        receipt = self.project / ".build/queuekeeper/remote/pool/source.json"
        for command in (("remote", "run", "pool", "--", "--repeat", "3", "--test-allowance", "45"),
                        ("run", "--repeat", "3", "pool", "--", "--test-allowance=45")):
            with self.subTest(command=command):
                status, output, error = self.qk(*command)
                self.assertEqual(status, 0, output + error)
                self.assertIn("its timeout is 2700s and the default test allowance is set to 45s;", error)
                self.assertEqual(json.loads(receipt.read_text())["result"]["receipt"]["timeout"], 2700)

    def test_a_whole_lane_counts_only_for_its_exact_commit_and_a_failure_is_its_status(self):
        self.assertEqual(self.qk("remote", "run", "fail")[0], 3)
        self.assertEqual(self.qk("remote", "passed", "fail")[0], 1)
        self.assertEqual(self.qk("remote", "run", "check", "--", "a")[0], 0)
        self.assertIn("Ran 3 tests", (self.project / ".build/queuekeeper/remote/check/run.log").read_text())
        # A filtered run is part of the lane, not a pass of it.
        self.assertEqual(self.qk("remote", "passed", "check")[0], 1)
        self.assertEqual(self.qk("remote", "run", "check")[0], 0)
        self.assertEqual(self.qk("remote", "passed", "check")[0], 0)
        (self.project / "README.md").write_text("next\n")
        commit_all(self.project)
        self.assertEqual(self.qk("remote", "passed", "check")[0], 1)
        self.assertEqual(self.qk("remote", "passed", "check", "--commit", self.commit)[0], 0)

    def test_a_toolkit_with_uncommitted_changes_goes_as_a_snapshot_and_counts_for_no_commit(self):
        # historical issue 104: the toolkit's working tree goes as the project's does, where it used to
        # be refused and the work kept on this Mac, which reads that same tree.
        head = git(self.toolkit, "rev-parse", "HEAD")
        settings = self.toolkit / "queuekeeper.json"
        settings.write_text(settings.read_text() + "\n")
        (self.toolkit / "untracked.txt").write_text("new\n")
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/check/source.json").read_text())
        self.assertEqual((receipt["commit"], receipt["snapshot"]), (self.commit, False))
        self.assertEqual((receipt["toolkitHead"], receipt["toolkitSnapshot"]), (head, True))
        self.assertEqual(git(self.toolkit, "rev-parse", f"{receipt['toolkit']}^"), head)
        self.assertIn(f"with the toolkit at {receipt['toolkit'][:12]}, a snapshot of its working tree on {head[:12]}",
                      error)
        # Another Mac ran the snapshot, untracked file included.
        kit = self.checkout(0).parent / "example-project"
        self.assertEqual(git(kit, "rev-parse", "HEAD"), receipt["toolkit"])
        self.assertEqual((kit / "queuekeeper.json").read_text(), settings.read_text())
        self.assertTrue((kit / "untracked.txt").is_file())
        # The toolkit checkout's own HEAD, index and working tree are as they were.
        self.assertEqual(git(self.toolkit, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.toolkit, "status", "--porcelain"), "M queuekeeper.json\n?? untracked.txt")
        # A run on a toolkit no branch holds is no pass of the project's commit.
        self.assertEqual(self.qk("remote", "passed", "check")[0], 1)
        status, _output, error = self.qk("remote", "admit", "--", "true")
        self.assertEqual(status, 0, error)
        # The positive control: with the toolkit committed, the same commit's run is a pass.
        git(self.toolkit, "checkout", "--", "queuekeeper.json")
        (self.toolkit / "untracked.txt").unlink()
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/check/source.json").read_text())
        self.assertEqual((receipt["toolkit"], receipt["toolkitHead"], receipt["toolkitSnapshot"]), (head, head, False))
        self.assertEqual(self.qk("remote", "passed", "check")[0], 0)

    def landed_ahead(self):
        """origin/main one commit ahead of the toolkit checkout's HEAD, as a landing fetched and not yet
        followed leaves it; returns that commit and HEAD."""
        head = git(self.toolkit, "rev-parse", "HEAD")
        (self.toolkit / "landed.txt").write_text("landed meanwhile\n")
        upstream = commit_all(self.toolkit)
        git(self.toolkit, "update-ref", "refs/remotes/origin/main", upstream)
        git(self.toolkit, "reset", "-q", "--hard", head)
        return upstream, head

    def sent_toolkit(self):
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/check/source.json").read_text())
        kit = self.checkout(0).parent / "example-project"
        self.assertEqual(git(kit, "rev-parse", "HEAD"), receipt["toolkit"])
        return receipt, error

    def test_a_clean_toolkit_checkout_on_main_only_behind_sends_origin_main(self):
        # historical issue 227: a dispatch sends origin/main's toolkit, and says so, rather than the HEAD of a
        # shared checkout left behind while a process ran from it.
        upstream, head = self.landed_ahead()
        receipt, error = self.sent_toolkit()
        self.assertEqual((receipt["toolkit"], receipt["toolkitHead"], receipt["toolkitCheckoutHead"],
                          receipt["toolkitSnapshot"]), (upstream, upstream, head, False))
        self.assertTrue((self.checkout(0).parent / "example-project/landed.txt").is_file())
        said = " ".join(error.split())
        self.assertIn(f"sending the toolkit at origin/main's {upstream[:12]}, not the shared checkout's HEAD "
                      f"{head[:12]}, which is clean, on main and 1 commit behind it", said)
        self.assertNotIn("behind its origin/main (last landed", said)
        # The checkout itself is untouched, and a landed toolkit counts for the project's commit.
        self.assertEqual((git(self.toolkit, "rev-parse", "HEAD"), git(self.toolkit, "status", "--porcelain")), (head, ""))
        self.assertEqual(self.qk("remote", "passed", "check")[0], 0)

    def test_a_toolkit_checkout_dirty_on_another_branch_diverged_or_current_sends_its_own_tree(self):
        # The negative controls: each keeps #104's rule, and the first three still name the gap.
        def dirty():
            (self.toolkit / "untracked.txt").write_text("new\n")
            return False

        def other_branch():
            git(self.toolkit, "checkout", "-q", "-b", "other")
            return False

        def diverged():
            (self.toolkit / "own.txt").write_text("a commit of its own\n")
            commit_all(self.toolkit)
            return False

        def current():
            git(self.toolkit, "update-ref", "refs/remotes/origin/main", git(self.toolkit, "rev-parse", "HEAD"))
            return True

        start = git(self.toolkit, "rev-parse", "HEAD")
        # Diverged comes last: another Mac's policy refresh fetches main, which must never move back.
        for make in (dirty, other_branch, current, diverged):
            with self.subTest(make.__name__):
                git(self.toolkit, "checkout", "-q", "main")
                git(self.toolkit, "reset", "-q", "--hard", start)
                git(self.toolkit, "clean", "-q", "-fd")
                upstream, _ = self.landed_ahead()
                is_current = make()
                head = git(self.toolkit, "rev-parse", "HEAD")
                receipt, error = self.sent_toolkit()
                sent = git(self.toolkit, "rev-parse", f"{receipt['toolkit']}^") if make is dirty else receipt["toolkit"]
                self.assertEqual(sent, head)
                self.assertEqual((receipt["toolkitHead"], receipt["toolkitCheckoutHead"]), (head, head))
                self.assertEqual(receipt["toolkitSnapshot"], make is dirty)
                said = " ".join(error.split())
                self.assertNotIn("sending the toolkit at origin/main", said)
                if is_current: self.assertNotIn("behind its origin/main", said)
                else: self.assertIn(f"is 1 commit behind its origin/main", said)
        git(self.toolkit, "checkout", "-q", "main")

    def test_work_taken_here_after_origin_main_was_sent_runs_while_the_checkout_is_as_it_was(self):
        # A run here reads the checkout, so what it must still hold is the checkout's HEAD, not origin/main's tree.
        upstream, head = self.landed_ahead()
        kit = {"commit": upstream, "head": upstream, "checkoutHead": head, "behind": 1}
        offered = remote.Offer("check", "`qk run --here check`", lambda host, sent: 0)
        offered.sent = {"commit": self.commit, "kit": kit}
        with patch.object(remote, "TOOLKIT_ROOT", self.toolkit):
            self.assertIsNone(remote.changed_since(self.project, offered))
            (self.toolkit / "queuekeeper.json").write_text("{}\n")
            self.assertIn("toolkit's working tree changed after", remote.changed_since(self.project, offered))

    def toolchain_match(self, expected="Xcode 99.0\nBuild version 99A1"):
        """What a plugin asks another Mac to match (plugins.DISPATCH_MATCH), read there by a command of the plugin's own:
        the Mac here read `expected`, and the other Mac's command prints another version."""
        return {"environment": {"EXAMPLE_TOOLCHAIN": self.temp.name},
                "reads": {"xcode": {"command": [sys.executable, "-c", "print('Xcode 98.0')"],
                                    "environment": {"EXAMPLE_TOOLCHAIN": self.temp.name}, "requires": self.temp.name}},
                "expected": {"xcode": expected},
                "refusal": f"the Xcode at {self.temp.name} is {{found}}, not the dispatcher's {{expected}}",
                "fix": "install this Mac's Xcode at that path on another Mac, or select with DEVELOPER_DIR an Xcode "
                       "the Macs have at the same path"}

    def test_a_different_toolchain_a_plugin_matches_on_the_farm_mac_is_refused(self):
        with patch.object(plugins, "DISPATCH_MATCH", [lambda location: self.toolchain_match()]):
            status, _output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 2)
        self.assertIn("not the dispatcher's Xcode 99.0", error)
        self.assertFalse(self.checkout(0).exists())

    def test_the_core_dispatches_with_no_toolchain_match_and_gives_the_work_what_a_plugin_matches(self):
        # Without a plugin, nothing is matched or selected: the dispatch refuses nothing and sets no variable.
        with patch.object(plugins, "DISPATCH_MATCH", []):
            status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        # A match the other Mac satisfies is not refused, and is reported with the receipt's host reads.
        agreed = self.toolchain_match("Xcode 98.0")
        with patch.object(plugins, "DISPATCH_MATCH", [lambda location: agreed]):
            status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)

    def test_local_admit_names_the_holder_when_its_wait_runs_out(self):
        with self.busy_mac("HEAVY_SLOT_DIR", "QUEUEKEEPER_GATE_LOCK_FILE", "--whole-host"):
            status, output, error = self.qk("admit", "--here", "--timeout", "1",
                                            "--", sys.executable, "-c", "print('work ran')")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertNotIn("work ran", output)
        self.assertIn("whole-host lane holding the host:", error)
        self.assertRegex(error, r"held.*; waited \d+s; nothing ran")
        events, unreadable = resources.read_log()
        self.assertEqual(unreadable, 0)
        self.assertTrue(any(event["event"] == "withdrawn" and event["outcome"] == "timed-out"
                            and "work ran" in event["label"] for event in events))

    def test_local_admit_reports_an_exhausted_wait_as_json(self):
        with self.busy_mac("HEAVY_SLOT_DIR", "QUEUEKEEPER_GATE_LOCK_FILE", "--whole-host"):
            status, output, error = self.qk("admit", "--here", "--json", "--timeout", "1",
                                            "--", sys.executable, "-c", "print('work ran')")
        self.assertEqual(status, resources.BUSY, output + error)
        result = json.loads(output)
        self.assertEqual({key: value for key, value in result.items() if key != "reason"},
                         {"schemaVersion": 1, "operation": "admit", "exitStatus": resources.BUSY,
                          "outcome": "timed-out", "commandRan": False, "timeoutSeconds": 1})
        self.assertIn("whole-host lane holding the host:", result["reason"])
        self.assertIn(result["reason"], error)
        self.assertNotIn("work ran", output)

    def test_admit_json_reports_an_exhausted_farm_wait(self):
        offered = remote.Offer("the command", "run here", None, hosts=("worker",))
        offered.status = offered.busy = "worker is busy"
        with self.busy_mac("HEAVY_SLOT_DIR", "QUEUEKEEPER_GATE_LOCK_FILE", "--whole-host"), \
                patch.object(cli, "redirected_stdin", return_value=False), \
                patch.object(remote, "first_command", return_value=offered):
            status, output, error = self.qk("admit", "--json", "--timeout", "0", "--", "true")
        self.assertEqual(status, resources.BUSY, output + error)
        result = json.loads(output)
        self.assertEqual((result["outcome"], result["commandRan"], result["timeoutSeconds"]),
                         ("timed-out", False, 0))
        self.assertIn("worker is busy", result["reason"])
        self.assertIn("whole-host lane holding the host:", result["reason"])
        self.assertIn(result["reason"], error)

    def test_admit_json_keeps_command_output_out_of_its_result(self):
        done = subprocess.run([sys.executable, str(Path(cli.__file__).resolve().parents[3] / "scripts/qk"),
                               "--project", str(self.project), "admit", "--here", "--json", "--",
                               sys.executable, "-c", "print('child stdout'); raise SystemExit(75)"],
                              cwd=self.project, capture_output=True, text=True, timeout=stretched(60))
        self.assertEqual(done.returncode, resources.BUSY, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout),
                         {"schemaVersion": 1, "operation": "admit", "exitStatus": resources.BUSY})
        self.assertIn("child stdout", done.stderr)

    def test_remote_admit_timeout_bounds_its_admission_wait_there(self):
        # Provisioning has its own admission, before the command asks for a slot.
        settings = self.project / "queuekeeper.json"
        project = json.loads(settings.read_text())
        del project["lanes"]["provision"]
        settings.write_text(json.dumps(project))
        execute = remote.execute

        def dispatch(root, config, host, work, **kwargs):
            self.assertEqual(work[:work.index("--")], ["admit", "--timeout", "1.0"])
            return execute(root, config, host, work, **kwargs)

        with self.busy_mac(kind="--whole-host"), patch.object(remote, "execute", side_effect=dispatch):
            status, output, error = self.qk("remote", "admit", "--timeout", "1",
                                            "--", sys.executable, "-c", "print('work ran')")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertNotIn("work ran", output)
        self.assertIn("whole-host lane holding the host:", error)
        self.assertRegex(error, r"held.*; waited \d+s; nothing ran")

    def test_remote_admit_refuses_invalid_timeout_before_dispatch(self):
        for value in ("-1", "nan", "inf"):
            with self.subTest(value=value), patch.object(remote, "execute") as dispatch:
                status, output, error = self.qk("remote", "admit", "--timeout", value, "--", "true")
                self.assertEqual(status, 2, output + error)
                self.assertIn("--timeout needs a number of seconds, 0 or more", error)
                dispatch.assert_not_called()

    def test_admit_runs_a_command_in_the_checkout_root(self):
        status, output, _error = self.qk("remote", "admit", "--", sys.executable, "-c",
                                          "import os; print('ran in', os.getcwd())")
        self.assertEqual(status, 0)
        self.assertIn(f"ran in {self.checkout(0).resolve()}", output)
        self.assertTrue((self.checkout(0) / ".build/provisioned").exists())
        self.assertIn("ran in", (self.project / ".build/queuekeeper/remote/admit/output.log").read_text())

    def test_a_dispatched_command_leaves_its_standard_output_exact_and_the_status_lines_on_standard_error(self):
        data = '{"data": [1, 2, 3]}\n'
        status, output, error = self.qk("remote", "admit", "--", sys.executable, "-c",
                                        f"import sys; sys.stderr.write('its own complaint\\n'); sys.stdout.write({data!r})")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(output, data)
        self.assertIn("its own complaint", error)
        self.assertIn(f"{self.checkout(0)} at ", error)
        kept = (self.project / ".build/queuekeeper/remote/admit/output.log").read_text()
        self.assertIn(data, kept)
        self.assertIn("its own complaint", kept)

    def test_a_diagnostic_admit_marks_the_nested_lanes_on_either_mac(self):
        reason = "deliberately paused its worker"
        command = ["sh", "-c", 'exec "$0" "$QUEUEKEEPER_ROOT/bin/qk" --project . run --here notes', sys.executable]
        with patch.dict(os.environ, {offload_host.TIMEOUT_EXCLUDE_VARIABLE: reason,
                                     "QUEUEKEEPER_ROOT": str(self.toolkit)}):
            status, output, error = self.admit_in(self.project, "--here", "--", *command)
            self.assertEqual(status, 0, output + error)
            status, output, error = self.qk("remote", "admit", "--", *command)
            self.assertEqual(status, 0, output + error)
        for checkout, slots in ((self.project, "HEAVY_SLOT_DIR"), (self.checkout(0), "FAKE_SLOTS")):
            with self.subTest(checkout=checkout):
                build = checkout / ".build/queuekeeper"
                for receipt in (build / "admit/source.json", build / "notes/source.json",
                                build / "notes/lanes/noted.json"):
                    found = json.loads(receipt.read_text())
                    self.assertEqual(found["timeoutCalibrationExcluded"], reason)
                self.assertEqual(found["outcome"], "passed")
                history = offload_host.timing_history(Path(os.environ[slots]))
                marked = [row for row in history if row["event"] == "run" and row["lane"] == "noted"]
                self.assertEqual(len(marked), 1, history)
                self.assertEqual(marked[0]["timeoutCalibrationExcluded"], reason)
                self.assertGreaterEqual(marked[0]["seconds"], 0)

    def test_a_command_asks_whether_it_was_sent_to_the_farm_mac_whatever_either_mac_is_called(self):
        # The documented check: the variable is set, whatever it holds (vocaro/queuekeeper#93).
        asks = [sys.executable, "-c", f"import os; sender = os.environ.get({remote.DISPATCHER!r}); "
                                      "print('sent by', sender); raise SystemExit(4 if sender else 0)"]
        # As macOS renames a Mac: this Mac's name, and the name another Mac is reached by.
        for sender, hostname in [(offload_host.mac_name(), "127.0.0.1"), ("Renamed-MacBook-Pro-5", "localhost")]:
            with self.subTest(sender=sender, hostname=hostname), patch.dict(os.environ, {"FAKE_HOSTNAME": hostname}), \
                    patch.object(offload_host, "mac_name", return_value=sender):
                # Another Mac's device record defers to one Mac only, by name, so each sender has a new one.
                self.record_there.unlink(missing_ok=True)
                status, output, error = self.qk("remote", "admit", "--", *asks)
                self.assertEqual(status, 4, output + error)
                self.assertIn(f"sent by {sender}", output)
                # The negative control: the same command, admitted on this Mac, finds nothing.
                status, output, error = self.qk("admit", "--here", "--", *asks)
                self.assertEqual(status, 0, output + error)

    def test_what_remote_admit_changed_there_comes_back_and_its_checkout_is_restored(self):
        # vocaro/queuekeeper#80: each run left its evidence untracked in its checkout, and later runs passed it over.
        writes = [sys.executable, "-c", "import pathlib, sys\n"
                  "pathlib.Path('evidence').mkdir(exist_ok=True)\n"
                  "pathlib.Path('evidence/' + sys.argv[1]).write_text('probed\\n')\n"
                  "pathlib.Path('.build').mkdir(exist_ok=True); pathlib.Path('.build/product').write_text('built')\n"
                  "raise SystemExit(int(sys.argv[2]))"]
        # Its exit status stays the command's, a failure's too; with --exclusive too, which is offered --if-free first.
        for name, options, code in [("first", [], 0), ("second", [], 3), ("third", ["--exclusive"], 0)]:
            with self.subTest(name=name):
                status, output, error = self.qk("remote", "admit", *options, "--", *writes, name, str(code))
                self.assertEqual(status, code, output + error)
                self.assertEqual((self.project / "evidence" / name).read_text(), "probed\n")
                self.assertIn(f"queuekeeper: applied here what the command changed on fake: evidence/{name}",
                              error)
                result = self.slot_receipt("admit")["result"]
                self.assertEqual(result["changes"], {"files": [f"evidence/{name}"]})
                # The checkout there is restored and taken again; its ignored products stay there, unmentioned.
                self.assertEqual(result["slot"], 0)
                self.assertEqual(git(self.checkout(0), "status", "--porcelain"), "")
                self.assertEqual((self.checkout(0) / ".build/product").read_text(), "built")
                self.assertNotIn("passing over", output + error)
                self.assertNotIn("`qk admit --here`", error)
                # Removed here, so that the next run is sent the commit's own tree, as this one was.
                shutil.rmtree(self.project / "evidence")
        # The negative control: a command that changes nothing applies nothing.
        status, output, error = self.qk("remote", "admit", "--", sys.executable, "-c", "pass")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("applied here", error)
        self.assertEqual(git(self.project, "status", "--porcelain"), "")

    def hold(self, key="iPhone", device=PHONE, owner="session-a"):
        record = devices.Record(self.record_here)
        revision = (record.entry(key) or {}).get("revision", 0)
        moment = lambda minutes: (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()
        return record.reserve(key, owner=owner, revision=revision, purpose="device run", release_by=moment(60),
                              device=device)

    def nothing_sent(self):
        return not (self.home / remote.ROOT / "repositories").exists()

    def test_every_run_makes_the_farm_macs_record_defer_physical_devices_to_this_mac(self):
        self.assertEqual(self.qk("remote", "run", "check")[0], 0)
        there = devices.Record(self.record_there)
        self.assertEqual(there.load()[devices.DEFERRED], offload_host.mac_name())
        revision = there.load()["revision"]
        self.assertEqual(self.qk("remote", "admit", "--", sys.executable, "-c", "pass")[0], 0)
        self.assertEqual(there.load()["revision"], revision)
        self.assertNotIn(devices.DEFERRED, devices.Record(self.record_here).load())
        # A run there cannot reserve a physical device in another Mac's own record, even one its command
        # spells in two parts, which the dispatch here does not see as a hardware UDID.
        udid = PHONE.replace("C", "D")
        helper = ("import os, runpy, sys; sys.path.insert(0, os.path.join(os.environ['QUEUEKEEPER_ROOT'], "
                  f"'src/python')); from queuekeeper.checkout import activate; activate(os.environ['QUEUEKEEPER_ROOT']); sys.argv[-1] = {udid[:9]!r} + {udid[9:]!r}; "
                  "runpy.run_module('queuekeeper_apple.devices', run_name='__main__')")
        status, output, error = self.qk("remote", "admit", "--", sys.executable, "-c", helper,
            "reserve", "iPhone", "--owner", "there", "--revision", "0", "--purpose", "p",
            "--release-by", "2099-01-01T00:00:00Z", "--device", "UDID")
        self.assertNotEqual(status, 0)
        self.assertIn(f"reserved in {offload_host.mac_name()}'s device record", error)
        self.assertIsNone(there.entry("iPhone"))

    def test_a_farm_mac_record_that_defers_elsewhere_or_holds_a_physical_device_stops_the_run(self):
        devices.platforms.discover()
        there = devices.Record(self.record_there)
        there.defer("another-mac")
        status, _output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 2)
        self.assertIn("cannot defer physical devices", error)
        self.assertIn("defers physical devices to another-mac", error)
        self.assertFalse((self.checkout(0) / ".build/provisioned").exists())
        there.defer(None)
        for key, identifier in (("iPhone", PHONE), ("AndroidPhone", ANDROID_PHONE)):
            with self.subTest(key=key):
                entry = there.reserve(key, owner="there", revision=0, purpose="p",
                                      release_by="2099-01-01T00:00:00Z", device=identifier)
                status, _output, error = self.qk("remote", "run", "check")
                self.assertEqual(status, 2)
                self.assertIn(f"{key} holds a physical device", error)
                self.assertNotIn(devices.DEFERRED, there.load())
                there.release(key, owner="there", revision=entry["revision"], outcome="o", restoration="r")

    def test_a_toolkit_without_the_senders_device_setup_module_is_refused_as_a_version_mismatch(self):
        # vocaro/queuekeeper#155: a sender from before the plugins left the core ran this module in a toolkit that
        # holds queuekeeper_apple.devices, and the refusal blamed a device record that nothing had read.
        old = lambda _self, mac: ["-m", "queuekeeper.apple.devices", "defer", mac]
        with patch("queuekeeper_mobile.lane.Devices.remote_setup", old):
            status, _output, error = self.qk("remote", "run", "check")
            said = " ".join(error.split())
            self.assertEqual(status, 2)
            head = git(self.toolkit, "rev-parse", "HEAD")
            self.assertIn(f"fake refused it: the toolkit sent at {head[:12]} has no module queuekeeper.apple.devices, "
                          "which the sending Mac's device setup runs (`python3 -m queuekeeper.apple.devices defer "
                          f"{offload_host.mac_name()}`): the sending Mac's Queuekeeper and the toolkit it sent are "
                          "different versions, and no device record was read or changed", said)
            self.assertIn("bring the sending Mac's Queuekeeper checkout to the toolkit it sends", said)
            # A checkout that is behind sent origin/main's toolkit, which the refusal names beside its own commit.
            upstream, head = self.landed_ahead()
            status, _output, error = self.qk("remote", "run", "check")
            self.assertEqual(status, 2)
            self.assertIn(f"the toolkit sent at {upstream[:12]}, origin/main's, from a checkout at {head[:12]} has no "
                          "module queuekeeper.apple.devices", " ".join(error.split()))
            said += " ".join(error.split())
        # Neither refusal is the record's, and neither sends the owner to it.
        self.assertNotIn("cannot defer physical devices", said)
        self.assertNotIn("decide which Mac's record holds physical devices", said)
        self.assertNotIn(devices.DEFERRED, devices.Record(self.record_there).load())
        self.assertFalse((self.checkout(0) / ".build/provisioned").exists())
        # The negative control: the same Macs with this toolkit's own setup defer and run.
        self.assertEqual(self.qk("remote", "run", "check")[0], 0)
        self.assertEqual(devices.Record(self.record_there).load()[devices.DEFERRED], offload_host.mac_name())

    def test_a_device_setup_that_fails_otherwise_than_by_its_records_refusal_does_not_blame_the_record(self):
        crash = "import sys; print('RuntimeError: no such table', file=sys.stderr); raise SystemExit(1)"
        with patch("queuekeeper_mobile.lane.Devices.remote_setup", lambda _self, _mac: ["-c", crash]):
            status, _output, error = self.qk("remote", "run", "check")
        said = " ".join(error.split())
        self.assertEqual(status, 2)
        self.assertIn("failed with status 1, which is not its device record's refusal: RuntimeError: no such table", said)
        self.assertIn("nothing here says that its device record is misconfigured", said)
        self.assertNotIn("cannot defer physical devices", said)
        self.assertNotIn("decide which Mac's record holds physical devices", said)
        self.assertFalse((self.checkout(0) / ".build/provisioned").exists())

    def test_a_run_carries_a_reservation_held_here_and_records_its_run_in_the_entry(self):
        held = self.hold()
        # During the run the entry here is active, with the dispatcher's process as the run's.
        probe = ("import json, os, sys; lease = json.loads(os.environ['QUEUEKEEPER_DEVICE_LEASE']); "
                 "entry = json.load(open(sys.argv[1]))['devices']['iPhone']; "
                 "print('lease', lease['record'], lease['devices'], lease['until']); "
                 "print('entry', entry['activeRun'], entry['hostProcessIdentifier'], len(entry['ownedProcesses']))")
        status, output, error = self.qk("remote", "admit", "--device", "iPhone", "--device-owner", "session-a",
                                         "--", sys.executable, "-c", probe, str(self.record_here))
        self.assertEqual(status, 0, error)
        self.assertIn(f"lease {offload_host.mac_name()} {{'iPhone': '{PHONE}'}} {held['expectedReleaseBy']}", output)
        self.assertIn(f"entry True {os.getpid()} 1", output)
        entry = devices.Record(self.record_here).entry("iPhone")
        self.assertEqual(devices.condition(entry), "held")
        self.assertEqual((entry["ownerChatID"], entry["state"]), ("session-a", "reserved"))
        self.assertEqual((entry["run"]["host"], entry["run"]["outcome"]), ("fake", "exit 0"))
        self.assertEqual(entry["run"]["work"][:2], ["admit", "--"])
        self.assertFalse(devices.running(entry))
        self.assertEqual(entry["revision"], held["revision"] + 3)
        # A failing run's status is its outcome, and the device stays held for the session to release.
        os.environ[devices.OWNER] = "session-a"
        self.assertEqual(self.qk("remote", "run", "fail", "--device", "iPhone")[0], 3)
        entry = devices.Record(self.record_here).entry("iPhone")
        self.assertEqual((devices.condition(entry), entry["run"]["outcome"]), ("held", "exit 3"))

    def leased(self, watches, status=0, *words):
        """`qk remote admit --device iPhone` of a command that counts its runs and exits with status, its devices'
        logs watched by watches; with words, those instead of admit's."""
        runs = Path(self.temp.name) / "runs"
        counting = [sys.executable, "-c", f"open({str(runs)!r}, 'a').write('x'); raise SystemExit({status})"]
        with patch.object(device_notifications, "watch", watches):
            result = self.qk("remote", *(words or ["admit", "--device", "iPhone", "--device-owner", "session-a",
                                                    "--", *counting]))
        return (*result, len(runs.read_text()) if runs.exists() else 0)

    def test_a_leased_run_a_notification_reached_is_unmeasured_and_sent_once_more(self):
        held = self.hold()
        watches = Watches(BANNER, {"watched": True, "presented": 0})
        status, _output, error, runs = self.leased(watches)
        self.assertEqual((status, runs), (0, 2), error)
        # The relay runs here, on the Mac whose record holds the reservation, once for each run.
        self.assertEqual(watches.devices, [PHONE, PHONE])
        self.assertIn("devices: unmeasured: a notification was presented as a banner, the first at 00:52:13", error)
        self.assertIn("the rerun saw no notification; its status 0 is the run's", error)
        # The rerun offers the commits the first run sent, without a snapshot or a push.
        self.assertEqual(error.count("remote: sending "), 1, error)
        self.assertIn(f"remote: offering {self.commit[:12]} to fake again", error)
        entry = devices.Record(self.record_here).entry("iPhone")
        self.assertEqual(devices.condition(entry), "held")
        self.assertFalse(devices.running(entry))
        self.assertEqual((entry["run"]["outcome"], entry["run"]["notificationWatch"]), ("exit 0",
                                                                                         {"watched": True, "presented": 0}))
        self.assertEqual(entry["run"]["host"], "fake")
        first = entry["run"]["rerunOf"]
        self.assertEqual((first["measured"], first["notificationWatch"], first["outcome"]), (False, BANNER, "exit 0"))
        self.assertEqual(first["work"][:2], ["admit", "--"])
        # Two runs, each marked active, given its connection and ended.
        self.assertEqual(entry["revision"], held["revision"] + 6)

    def test_leased_admit_reports_the_declared_budget_before_dispatch_and_after_admission(self):
        held = self.hold()
        marker = "device command started"
        watches = Watches({"watched": True, "presented": 0})
        status, output, error, _runs = self.leased(watches, 0, "admit", "--time-limit", "3600",
                                                  "--device", "iPhone", "--device-owner", "session-a",
                                                  "--", sys.executable, "-c", f"print({marker!r})")
        self.assertEqual(status, 0, output + error)
        before = next(line for line in error.splitlines() if "iPhone before dispatch" in line)
        lines = error.splitlines()
        after, = [line for line in lines if "iPhone after" in line]
        self.assertRegex(after, r"after [0-9.]+s waiting for admission: [0-9]+s left")
        for line in (before, after):
            self.assertIn(held["expectedReleaseBy"], line)
            self.assertIn("the 3600s run budget plus cleanup no longer fits", line)
        # The command's own output is on standard output, the Mac's status lines on standard error.
        self.assertIn(marker, output.splitlines())
        self.assertNotIn(PHONE, before + after)

    def test_a_leased_run_no_notification_reached_runs_once_with_its_status(self):
        self.hold()
        watches = Watches({"watched": True, "presented": 0})
        status, _output, error, runs = self.leased(watches, 4)
        self.assertEqual((status, runs), (4, 1), error)
        self.assertEqual(watches.devices, [PHONE])
        self.assertNotIn("notification was presented", error)
        self.assertNotIn("could not be read", error)
        self.assertNotIn("again", error)
        entry = devices.Record(self.record_here).entry("iPhone")
        self.assertEqual((entry["run"]["outcome"], entry["run"]["notificationWatch"]["presented"]), ("exit 4", 0))
        self.assertNotIn("rerunOf", entry["run"])
        # A log this Mac could not read, as without the device's cable here, is said and keeps the run's status.
        status, _output, error, runs = self.leased(Watches({"watched": False, "presented": 0, "detail": "why"}), 0)
        self.assertEqual((status, runs), (0, 2), error)
        self.assertIn("devices: iPhone's log could not be read during the run (why)", error)
        self.assertFalse(devices.Record(self.record_here).entry("iPhone")["run"]["notificationWatch"]["watched"])

    def test_a_leased_rerun_a_notification_reaches_too_is_unmeasured_and_not_sent_a_third_time(self):
        self.hold()
        watches = Watches(BANNER, {**BANNER, "presented": 2, "first": "01:02:03"}, BANNER)
        status, _output, error, runs = self.leased(watches)
        self.assertEqual((status, runs), (devices.UNMEASURED, 2), error)
        self.assertEqual(len(watches.devices), 2)
        self.assertIn("unmeasured again: 2 notifications were presented as a banner, the first at 01:02:03", error)
        self.assertIn("Not run a third time: ask the owner to check Do Not Disturb on iPhone", error)
        self.assertIn("remote: the run is unmeasured; iPhone stays reserved", error)
        entry = devices.Record(self.record_here).entry("iPhone")
        self.assertEqual(devices.condition(entry), "held")
        self.assertFalse(devices.running(entry))
        self.assertEqual(entry["run"]["rerunOf"]["measured"], False)

    def test_a_run_without_a_device_watches_nothing(self):
        self.hold()
        watches = Watches(BANNER)
        runs = Path(self.temp.name) / "runs"
        status, _output, error, count = self.leased(watches, 0, "admit", "--", sys.executable, "-c",
                                                    f"open({str(runs)!r}, 'a').write('x')")
        self.assertEqual((status, count, watches.devices), (0, 1, []), error)
        self.assertNotIn("notification", error)
        self.assertNotIn("left in the reservation", _output + error)

    def test_a_leased_lane_and_every_leased_device_are_watched(self):
        self.hold()
        self.hold("iPad", device=TABLET)
        os.environ[devices.OWNER] = "session-a"
        # A banner on either device makes the run unmeasured, and the lane is sent once more.
        watches = Watches({"watched": True, "presented": 0}, BANNER)
        status, output, error, _runs = self.leased(watches, 0, "run", "check", "--device", "iPhone", "--device", "iPad")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(watches.devices, [PHONE, TABLET, PHONE, TABLET])
        self.assertEqual(error.count("iPhone and iPad before dispatch"), 2)
        self.assertEqual(error.count("iPhone and iPad after"), 2)
        self.assertIn("devices: unmeasured: a notification was presented as a banner, the first at 00:52:13", error)
        self.assertIn(f"remote: offering {self.commit[:12]} to fake again", error)
        for key in ("iPhone", "iPad"):
            run = devices.Record(self.record_here).entry(key)["run"]
            self.assertEqual(run["rerunOf"]["notificationWatch"]["devices"],
                             {"iPhone": {"watched": True, "presented": 0}, "iPad": BANNER})
            self.assertEqual((run["outcome"], run["notificationWatch"]["presented"]), ("exit 0", 0))

    def test_a_device_the_session_does_not_hold_idle_is_refused_before_anything_is_sent(self):
        record = devices.Record(self.record_here)
        arguments = ["remote", "admit", "--device", "iPhone", "--device-owner", "session-a", "--",
                     sys.executable, "-c", "pass"]
        status, _output, error = self.qk(*arguments)
        self.assertEqual(status, 2)
        self.assertIn("shows it absent", error)
        self.hold(owner="session-b")
        self.assertIn("shows it held by session-b", self.qk(*arguments)[2])
        entry = record.entry("iPhone")
        record.update("iPhone", owner="session-b", revision=entry["revision"], activeRun=True,
                      hostProcessIdentifier=os.getpid())
        self.assertIn("shows it active by session-b", self.qk(*arguments)[2])
        self.hold("Example Duo 1", device=DUO)
        status, _output, error = self.qk("remote", "admit", "--device", "Example Duo 1", "--device-owner",
                                          "session-a", "--", sys.executable, "-c", "pass")
        self.assertEqual(status, 2)
        self.assertIn("not a physical device", error)
        status, _output, error = self.qk("remote", "admit", "--device", "Example Duo 1", "--", sys.executable, "-c", "pass")
        self.assertIn("name the session whose reservations --device carries", error)
        # Once the approval a reservation made before 2026-11-06 recorded has ended, it sends nothing.
        self.hold("iPad", device=PHONE.replace("C", "D"))
        value = json.loads(Path(self.record_here).read_text())
        ended = lambda minutes: (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()
        value["devices"]["iPad"]["approval"] = {"by": "owner", "at": ended(-90), "until": ended(-30)}
        Path(self.record_here).write_text(json.dumps(value))
        status, _output, error = self.qk("remote", "admit", "--device", "iPad", "--device-owner", "session-a",
                                          "--", sys.executable, "-c", "pass")
        self.assertEqual(status, 2)
        self.assertIn("the owner's approval of iPad ended at", error)
        self.assertTrue(self.nothing_sent())
        self.assertEqual(record.entry("iPhone")["ownerChatID"], "session-b")
        self.assertEqual(devices.condition(record.entry("iPad")), "held")

    def test_a_command_that_names_a_physical_device_no_reservation_covers_is_refused(self):
        self.hold()
        name = ["--", sys.executable, "-c", "import sys; print('named', sys.argv[1])", f"id={PHONE.lower()}"]
        status, _output, error = self.qk("remote", "admit", *name)
        self.assertEqual(status, 2)
        self.assertIn(f"names iPhone's device {PHONE}, which no --device covers", error)
        self.assertTrue(self.nothing_sent())
        # A simulator's UDID needs no reservation here, and a covered device runs.
        self.assertEqual(self.qk("remote", "admit", "--", sys.executable, "-c", "pass", DUO)[0], 0)
        status, output, _error = self.qk("remote", "admit", "--device", "iPhone", "--device-owner", "session-a", *name)
        self.assertEqual(status, 0)
        self.assertIn(f"named id={PHONE.lower()}", output)
        # qk run keeps a lane that would go to another Mac on this Mac when it names a physical device.
        status, output, error = self.run_here("gate", "--", PHONE)
        self.assertEqual(status, 0, error)
        self.assertIn("another Mac uses only under a reservation", error)
        self.assertIn(f"Ran 2 tests in {self.project.resolve()}", (self.project / ".build/queuekeeper/gate/run.log").read_text())

    def test_a_command_that_names_a_hardware_udid_no_entry_holds_is_refused_without_a_device(self):
        # Another Mac reaches a paired device whether or not this Mac's record has an entry for it.
        self.hold()
        older = "ab12" * 10
        # Forty hex digits that the checkout's Git does not know, even another repository's commit, may be
        # an older device's UDID.
        elsewhere = git(self.toolkit, "rev-parse", "HEAD")
        for words, udid in [(["admit", "--", sys.executable, "-c", "pass", "id=00008020-0011223344556677"],
                             "00008020-0011223344556677"),
                            (["run", "check", "--", f"platform=iOS,id={older}"], older.upper()),
                            (["admit", "--", "git", "show", elsewhere], elsewhere.upper()),
                            # Declared, but inside a shell string, as historical issue 67's checkout was (#91).
                            (["admit", "--git-commit", f"{self.toolkit}={elsewhere}", "--", "bash", "-c",
                              f"git -C dependency checkout -q --detach {elsewhere}"], elsewhere.upper()),
                            # A signing identity's setting covers only the digits it takes (#86).
                            (["admit", "--", "env", f"SIGN_IDENTITY={IDENTITY}", sys.executable, "-c", "pass", older],
                             older.upper())]:
            with self.subTest(words):
                status, _output, error = self.qk("remote", *words)
                self.assertEqual(status, 2)
                self.assertIn(f"names the hardware UDID {udid}, which no entry of this Mac's record holds and no "
                              "--device covers: reserve its device here under a key and add --device KEY. ", error)
                self.assertIn("Nothing was sent", error)
                # Forty hex digits may be another repository's commit, which --git-commit declares only as an
                # argument of its own; the 8-16 form never is one (#91).
                foreign = ("If it is instead a commit of another repository, which this checkout's Git lacks, "
                           "declare it with `qk remote admit --git-commit REPOSITORY=SHA` and pass the hash as a "
                           "separate argument: the option never exempts a hash inside a shell string")
                if len(udid) == 40: self.assertIn(foreign, error)
                else: self.assertNotIn("--git-commit", error)
                self.assertTrue(self.nothing_sent())
        # Positive controls: nothing named, a simulator's UUID, the checkout's commit by its whole hash and
        # abbreviated, and a SHA-256.
        self.assertEqual(self.qk("remote", "admit", "--", sys.executable, "-c", "pass")[0], 0)
        named = [DUO, self.commit, self.commit[:12], "ab" * 32]
        status, output, error = self.qk("remote", "admit", "--", sys.executable, "-c",
                                         "import sys; print('named', *sys.argv[1:])", *named)
        self.assertEqual(status, 0, error)
        self.assertIn(f"named {' '.join(named)}", output)
        # A code-signing identity's SHA-1, which has an older UDID's shape, where a signing setting or
        # codesign's option takes it (#86).
        status, output, error = self.qk(
            "remote", "admit", "--", "env", f"SIGN_IDENTITY={IDENTITY}", sys.executable, "-c",
            "import os, sys; print('signed', os.environ['SIGN_IDENTITY'], *sys.argv[1:])",
            f"CODE_SIGN_IDENTITY={IDENTITY.lower()}", "codesign -f -s", IDENTITY)
        self.assertEqual(status, 0, error)
        self.assertIn(f"signed {IDENTITY} CODE_SIGN_IDENTITY={IDENTITY.lower()} codesign -f -s {IDENTITY}", output)

    def test_a_verified_foreign_commit_argument_runs_without_a_device_reservation(self):
        # A real commit in another repository, absent from the caller and from another Mac's checkout.
        elsewhere = git(self.toolkit, "rev-parse", "HEAD")
        self.assertFalse(devices.git_object(elsewhere, self.project))
        declaration = f"{self.toolkit}={elsewhere}"
        status, output, error = self.qk(
            "remote", "admit", "--git-commit", declaration, "--", sys.executable, "-c",
            "import sys; print('foreign', sys.argv[1])", elsewhere)
        self.assertEqual(status, 0, error)
        self.assertIn(f"foreign {elsewhere}", output)
        self.assertFalse(devices.git_object(elsewhere, self.checkout(0)))

    def test_foreign_commit_declarations_preserve_hardware_checks_and_require_a_commit(self):
        elsewhere = git(self.toolkit, "rev-parse", "HEAD")
        declaration = f"{self.toolkit}={elsewhere}"
        for word in [f"platform=iOS,id={elsewhere}", "ab12" * 10, PHONE]:
            with self.subTest(word=word):
                status, _output, error = self.qk(
                    "remote", "admit", "--git-commit", declaration, "--", sys.executable, "-c", "pass", word)
                self.assertEqual(status, 2)
                self.assertIn("hardware UDID", error)
                self.assertTrue(self.nothing_sent())
        status, _output, error = self.qk(
            "remote", "admit", "--git-commit", declaration, "--", "tool", "--device", elsewhere)
        self.assertEqual(status, 2)
        self.assertIn("hardware UDID", error)
        self.assertTrue(self.nothing_sent())
        # A known device stays a device, even when its identifier is also a real commit.
        self.hold(device=elsewhere.upper())
        status, _output, error = self.qk(
            "remote", "admit", "--git-commit", declaration, "--", sys.executable, "-c", "pass", elsewhere)
        self.assertEqual(status, 2)
        self.assertIn("which no --device covers", error)
        self.assertTrue(self.nothing_sent())
        tree = git(self.toolkit, "rev-parse", "HEAD^{tree}")
        # Replacement refs can make an arbitrary forty-digit identifier look like a commit.
        # The declaration must verify the object itself, not a replacement for it.
        forged = "ab12" * 10
        git(self.toolkit, "replace", "-f", forged, elsewhere)
        self.assertEqual(git(self.toolkit, "cat-file", "-t", forged), "commit")
        for invalid in [str(self.toolkit), f"{self.toolkit}=HEAD", f"{self.project}={elsewhere}",
                        f"{self.toolkit}={tree}", f"{self.toolkit}={'ab12' * 10}"]:
            with self.subTest(invalid=invalid):
                status, _output, error = self.qk(
                    "remote", "admit", "--git-commit", invalid, "--", sys.executable, "-c", "pass", elsewhere)
                self.assertEqual(status, 2)
                self.assertIn("--git-commit", error)
                self.assertTrue(self.nothing_sent())

    def test_recovering_a_run_sent_here_waits_for_what_on_the_farm_mac_names_its_device(self):
        # Its own device, which no other test's processes name, nor another run's of this suite (#80).
        udid = f"00008730-{uuid.uuid4().hex[:16].upper()}"
        held = self.hold(device=udid)
        record = devices.Record(self.record_here)
        dispatcher = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(dispatcher.wait)
        self.addCleanup(dispatcher.kill)
        entry = record.update("iPhone", owner="session-a", revision=held["revision"], activeRun=True,
                              hostProcessIdentifier=dispatcher.pid, run={"host": "fake", "startedAt": devices.now()})
        dispatcher.kill()
        dispatcher.wait()
        # The fake other Mac is this Mac: a process there that names the device keeps it, so it lists this Mac's
        # real processes here, not the census setUp gave it.
        for name in ("ps", "lsof"): (self.tools / name).unlink()
        user =subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", f"platform=iOS,id={udid}"])
        self.addCleanup(user.wait)
        self.addCleanup(user.kill)
        with self.assertRaisesRegex(devices.Refused, f"(?s)went to fake, where these may still use its device.*PID {user.pid}, "):
            record.recover("iPhone", by="owner", revision=entry["revision"], verified="nothing on the device")
        self.assertEqual(devices.condition(record.entry("iPhone")), "orphan")
        user.kill()
        user.wait()
        # So does a process left over in a checkout there since the run started, which names nothing.
        checkout = self.checkout(0)
        checkout.mkdir(parents=True)
        left = subprocess.Popen(["sleep", "60"], cwd=checkout)
        self.addCleanup(left.wait)
        self.addCleanup(left.kill)
        with self.assertRaisesRegex(devices.Refused, f"PID {left.pid}, started .* since the run did, left over from a run"):
            record.recover("iPhone", by="owner", revision=entry["revision"], verified="nothing on the device")
        left.kill()
        left.wait()
        # Another recovery's census of the device names it but only reads, so it holds nothing (#80).
        census = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)",
                                   json.dumps({"device": {"udid": udid, "root": remote.ROOT, "since": None}})])
        self.addCleanup(census.wait)
        self.addCleanup(census.kill)
        recovered = record.recover("iPhone", by="owner", revision=entry["revision"], verified="nothing on the device")
        self.assertEqual((recovered["state"], recovered["recovery"]["offload"]["host"]), ("released", "fake"))

    def test_a_device_run_names_only_its_devices_and_is_bounded(self):
        held = self.hold()
        # A hardware UDID the record holds under no key, in either form, is a device the run does not hold, as
        # is another entry's simulator; the record's own device, in any case, a UUID it does not know, a commit
        # of the checkout by its whole hash and a SHA-256 are not.
        self.hold("Example Duo 1", device=DUO, owner="session-b")
        device = ["--device", "iPhone", "--device-owner", "session-a", "--", sys.executable, "-c", "pass"]
        for other in ["00008020-0011223344556677", "AB12" * 10, DUO]:
            with self.subTest(other):
                status, _output, error = self.qk("remote", "admit", *device, f"id={other}")
                self.assertEqual(status, 2)
                self.assertIn(f"the command names {other}", error)
                self.assertTrue(self.nothing_sent())
        status, _output, error = self.qk("remote", "admit", *device, f"id={PHONE.lower()}",
                                          "C6E2A1F4-1D2B-4E5F-8A9B-0C1D2E3F4A5B", self.commit, "ab" * 32)
        self.assertEqual(status, 0, error)
        self.assertEqual(devices.condition(devices.Record(self.record_here).entry("iPhone")), "held")
        # The dispatch stops the run there once the reservation leaves no more than its reserve.
        entry = devices.Record(self.record_here).entry("iPhone")
        remaining = (devices.moment(entry["expectedReleaseBy"]) - datetime.now(timezone.utc)).total_seconds()
        # The sleeper says in a file, as well as on its output, that it has started.
        marker = self.project.parent / "sleeping"
        sleeper = ["--device", "iPhone", "--device-owner", "session-a", "--", sys.executable, "-c",
                   "import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); print('sleeping', flush=True); "
                   "time.sleep(120)", str(marker)]
        # The bound is what the reservation leaves when the run begins, less its reserve: the reserve is taken
        # then, so no wait under load uses the bound up before it starts. The bound may pass while the dispatch
        # still sends, provisions or starts the command, a run that is no pass either (the next test); here the
        # dispatch sees it pass only once the command runs, so that what it stops is the command (#317).
        begin, expired = leases.Lease.begin, leases.Lease.expired
        def beginning(lease, run):
            lease.keep = (lease.deadline - datetime.now(timezone.utc)).total_seconds() - 6
            return begin(lease, run)
        with patch.object(devices, "MINIMUM", 1), \
                patch.object(devices, "TERMINATION", remaining - devices.RESTORATION - 6), \
                patch.object(leases.Lease, "begin", beginning), \
                patch.object(leases.Lease, "expired", lambda lease: marker.exists() and expired(lease)):
            started = time.monotonic()
            status, output, error = self.qk("remote", "admit", *sleeper)
        # The run's few seconds are the behavior under test; only this ceiling on its stop stretches by load.
        self.assertLess(time.monotonic() - started, stretched(60), error)
        self.assertIn("sleeping", output)
        self.assertNotEqual(status, 0)
        self.assertIn("bound, which its device reservations set; asking fake to stop it", error)
        entry = devices.Record(self.record_here).entry("iPhone")
        self.assertEqual(devices.condition(entry), "held")
        self.assertRegex(entry["run"]["outcome"], r"^stopped at its [1-5]s bound, then exit [1-9]")
        self.assertGreater(entry["revision"], held["revision"])

    def test_a_bounded_run_on_the_farm_mac_takes_its_reservation_from_the_lease(self):
        self.hold()
        helper = ("import os, runpy, sys; sys.path.insert(0, os.path.join(os.environ['QUEUEKEEPER_ROOT'], "
                  "'src/python')); from queuekeeper.checkout import activate; activate(os.environ['QUEUEKEEPER_ROOT']); runpy.run_module('queuekeeper_apple.devices', run_name='__main__')")
        launch = [sys.executable, "-c", helper, "run"]
        # The checkout there knows the commit's whole hash too, so it names no device there either.
        ran = [sys.executable, "-c", "print('ran there')", self.commit]
        status, output, error = self.qk("remote", "admit", "--device", "iPhone", "--device-owner", "session-a", "--",
                                         *launch, "iPhone", "--", *ran)
        self.assertEqual(status, 0, output + error)
        self.assertIn("ran there", output)
        self.assertIn("exited with status 0; iPhone stays reserved", error)
        # Without the reservation it carries, another Mac's record refuses the device.
        status, output, error = self.qk("remote", "admit", "--", *launch, "iPhone", "--", *ran)
        self.assertNotEqual(status, 0)
        self.assertIn(f"physical devices are reserved in {offload_host.mac_name()}'s device record", error)
        self.assertNotIn("ran there", output)

    def test_admit_passes_the_model_or_exclusive_admission_on_to_the_farm_mac(self):
        probe = (f"import json, os; token = json.loads(os.environ[{resources.TOKEN!r}]); "
                 "print('held', token.get('exclusive'), token.get('model'))")
        for options, held in [([], "False False"), (["--model"], "False True"), (["--exclusive"], "True True")]:
            with self.subTest(options):
                status, output, error = self.qk("remote", "admit", *options, "--", sys.executable, "-c", probe)
                self.assertEqual(status, 0, error)
                self.assertIn(f"held {held}", output)
        # Exclusive admission holds the model already.
        with self.assertRaises(SystemExit) as refused:
            self.qk("remote", "admit", "--model", "--exclusive", "--", "true")
        self.assertEqual(refused.exception.code, 2)

    def test_a_heavy_lane_command_sent_as_exclusive_work_is_refused_and_any_other_is_not(self):
        # 2026-11-12: a gate suite sent with `remote admit --exclusive` held every slot of another Mac, queued and
        # then running, for 33 minutes, while every other lane went to this Mac.
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        lane = settings["lanes"]["suite"] = {"command": [sys.executable, "-c", "print('Ran 1 suite test')"],
                                             "resource": "heavy"}
        lane = lane["command"]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)
        for action in (["remote", "admit"], ["admit", "--here"]):
            with self.subTest(action):
                status, output, error = self.qk(*action, "--exclusive", "--", *lane)
                self.assertEqual(status, 2, output + error)
                self.assertIn("is the suite lane's, which its configuration admits as heavy work, never exclusive", error)
                self.assertNotIn("Ran", output)
                # The same command as heavy work runs, and so does exclusive work that is no heavy lane's.
                self.assertEqual(self.qk(*action, "--", *lane)[0], 0)
                status, output, error = self.qk(*action, "--exclusive", "--", sys.executable, "-c", "print('quiet')")
                self.assertEqual(status, 0, output + error)
                # Run here, the command writes to this process's own descriptors, which the test does not capture.
                if action[0] == "remote": self.assertIn("quiet", output)

    def quick_exclusive_offers(self, park):
        """Give the toolkit the dispatcher runs offers a second apart, parked after park seconds."""
        path = self.toolkit / "src/python/queuekeeper/remote.py"
        source = path.read_text()
        for fixed, quick in [(f"EXCLUSIVE_PARK_SECONDS = {remote.EXCLUSIVE_PARK_SECONDS}", f"EXCLUSIVE_PARK_SECONDS = {park}"),
                             (f"OVERFLOW_WAIT, OVERFLOW_WAIT_MAX = {remote.OVERFLOW_WAIT}, {remote.OVERFLOW_WAIT_MAX}",
                              "OVERFLOW_WAIT, OVERFLOW_WAIT_MAX = 1, 1")]:
            self.assertIn(fixed, source)
            source = source.replace(fixed, quick)
        path.write_text(source)
        commit_all(self.toolkit)

    @contextlib.contextmanager
    def exclusive_dispatch(self):
        """`qk remote admit --exclusive` from a dispatcher of its own: yields its log, and waits for its end."""
        log = Path(self.temp.name) / "exclusive.log"
        with log.open("w") as output:
            dispatcher = subprocess.Popen([sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project),
                                           "remote", "admit", "--exclusive", "--", sys.executable, "-c",
                                           "print('exclusive ran')"], stdout=output, stderr=subprocess.STDOUT)
        try:
            yield log, dispatcher
            dispatcher.wait(timeout=stretched(300))
        finally:
            if dispatcher.poll() is None:
                dispatcher.kill()
                dispatcher.wait()

    def until_said(self, log, phrase, dispatcher):
        deadline = time.monotonic() + stretched(120)
        while phrase not in log.read_text() and dispatcher.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertIn(phrase, log.read_text())

    def ordinary_there(self, timeout):
        """One heavy job's admission on another Mac, waiting at most timeout seconds: its exit status."""
        return subprocess.run([sys.executable, "-m", "queuekeeper.resources", "--timeout", str(timeout), "--",
                               sys.executable, "-c", "pass"], capture_output=True, preexec_fn=host_isolation.default_signals,
                              env={**os.environ, "PYTHONPATH": host_isolation.pythonpath(),
                                   "HEAVY_SLOT_DIR": os.environ["FAKE_SLOTS"],
                                   "QUEUEKEEPER_GATE_LOCK_FILE": os.environ["FAKE_GATE"]}, timeout=stretched(120)).returncode

    def test_exclusive_work_offered_to_a_busy_farm_mac_leaves_it_taking_other_work(self):
        self.quick_exclusive_offers(3600)
        with self.exclusive_dispatch() as (log, dispatcher):
            with self.busy_mac(kind=None):
                self.until_said(log, "holding no place in its queue", dispatcher)
                # Queued there, the exclusive work would hold this job back until it had run, after the holder.
                self.assertEqual(self.ordinary_there(stretched(30)), 0, log.read_text())
                self.assertIsNone(dispatcher.poll(), log.read_text())
                self.assertNotIn("exclusive ran", log.read_text())
        self.assertEqual(dispatcher.returncode, 0, log.read_text())
        self.assertIn("exclusive ran", log.read_text())
        self.assertNotIn("takes its place", log.read_text())

    def test_exclusive_work_the_farm_mac_keeps_declining_takes_its_place_there_and_its_slots_drain(self):
        self.quick_exclusive_offers(0)
        with self.exclusive_dispatch() as (log, dispatcher):
            with self.busy_mac(kind=None):
                self.until_said(log, "takes its place in fake's queue", dispatcher)
                queue = Path(os.environ["FAKE_SLOTS"]) / resources.QUEUE
                deadline = time.monotonic() + stretched(60)
                while time.monotonic() < deadline and not any(
                        not waiter.get("ordinary") and not waiter.get("wholeHost")
                        for waiter in (json.loads(queue.read_text()).get("waiters", []) if queue.exists() else [])):
                    time.sleep(0.1)
                # Queued, it holds later work back while the holder's slot drains toward it, as before.
                self.assertNotEqual(self.ordinary_there(2), 0, log.read_text())
        self.assertEqual(dispatcher.returncode, 0, log.read_text())
        self.assertIn("exclusive ran", log.read_text())

    @patch.object(remote, "CHECKOUTS", 2)
    def test_a_checkout_a_run_left_changed_is_kept_and_passed_over(self):
        self.assertEqual(self.qk("remote", "run", "check")[0], 0)
        (self.checkout(0) / "stray.txt").write_text("left by a run\n")
        status, _output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0)
        self.assertIn("passing over", error)
        self.assertTrue((self.checkout(0) / "stray.txt").exists())
        self.assertEqual(git(self.checkout(1), "rev-parse", "HEAD"), self.commit)
        (self.checkout(1) / "stray.txt").write_text("left by a run\n")
        status, _output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 2)
        self.assertIn("inspect and remove them", error)

    @patch.object(remote, "CHECKOUTS", 3)
    def test_a_run_takes_the_free_slot_whose_last_tree_is_nearest_its_commit(self):
        """A slot whose builds last ran on another tree rebuilds what differs, 400 to 700 s on another Mac
        (#183), so a run takes the free slot whose checkout last held the tree nearest its commit's."""
        results = self.project / ".build/queuekeeper/remote/check"
        slot = lambda: json.loads((results / "source.json").read_text())["result"]["slot"]
        run = lambda: self.qk("remote", "run", "check")
        status, output, error = run()
        self.assertEqual((status, slot()), (0, 0), output + error)
        self.assertIn("slot 0: no checkout yet, so its builds are cold", error)
        first = self.commit
        # Slot 1 at a commit two files from the first, while a stray file keeps slot 0 out of the way.
        (self.checkout(0) / "stray.txt").write_text("left by a run\n")
        (self.project / "one.txt").write_text("one\n")
        (self.project / "two.txt").write_text("two\n")
        second = commit_all(self.project)
        status, output, error = run()
        self.assertEqual((status, slot()), (0, 1), output + error)
        (self.checkout(0) / "stray.txt").unlink()
        self.assertEqual([git(self.checkout(index), "rev-parse", "HEAD") for index in (0, 1)], [first, second])
        # The second commit's tree is slot 1's, so it goes there, not to slot 0 first in index order.
        status, output, error = run()
        self.assertEqual((status, slot()), (0, 1), output + error)
        self.assertIn("slot 1: its last tree is the commit's, so its builds are warm", error)
        # Nearness is the tree's, not ancestry's: a later commit with the first's tree goes to slot 0.
        for name in ("one.txt", "two.txt"): (self.project / name).unlink()
        commit_all(self.project)
        status, output, error = run()
        self.assertEqual((status, slot()), (0, 0), output + error)
        self.assertIn("slot 0: its last tree is the commit's, so its builds are warm", error)
        # One file from slot 0's tree and three from slot 1's: the nearer one, and the log counts what differs.
        (self.project / "three.txt").write_text("three\n")
        commit_all(self.project)
        status, output, error = run()
        self.assertEqual((status, slot()), (0, 0), output + error)
        self.assertIn("slot 0: 1 file differs from its last tree", error)
        # A busy nearest slot leaves the next nearest: slot 1, three files away, before slot 2, which has none.
        lock = os.open(self.checkout(0).parents[1] / "0.lock", os.O_RDWR)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (self.project / "four.txt").write_text("four\n")
            commit_all(self.project)
            status, output, error = run()
        finally:
            os.close(lock)
        self.assertEqual((status, slot()), (0, 1), output + error)
        self.assertIn("slot 1: 4 files differ from its last tree", error)

    def test_slots_are_ordered_by_the_files_that_differ_and_then_by_index(self):
        base = Path(self.temp.name) / "slots"
        repository = base / "repository"
        repository.mkdir(parents=True)
        git(repository, "init", "-q")
        (repository / "a.txt").write_text("a\n")
        first = commit_all(repository)
        (repository / "b.txt").write_text("b\n")
        second = commit_all(repository)
        for index, commit in [(0, first), (1, second), (2, first)]:
            git(repository, "worktree", "add", "-q", "--detach", str(base / str(index) / "example"), commit)
        self.assertEqual(offload_host.nearest(base, 4, "example", second), ([1, 0, 2, 3], {0: 1, 1: 0, 2: 1, 3: None}))
        self.assertEqual(offload_host.nearest(base, 4, "example", first)[0], [0, 2, 1, 3])
        # The negative controls: without a commit, or with one no slot can compare, index order.
        self.assertEqual(offload_host.nearest(base, 4, "example", None), ([0, 1, 2, 3], dict.fromkeys(range(4))))
        self.assertEqual(offload_host.nearest(base, 4, "example", "0" * 40)[0], [0, 1, 2, 3])
        self.assertEqual(offload_host.nearness(None, base / "0" / "example"),
                         "its last tree could not be compared with the commit's")

    def test_a_decline_says_which_checkouts_are_passed_over_and_what_a_run_changed_in_them(self):
        # As on worker (vocaro/queuekeeper#44): two checkouts a run left with a changed sample.epub, two busy.
        base = Path(self.temp.name) / "slots"
        repository = base / "repository"
        (repository / "Resources").mkdir(parents=True)
        git(repository, "init", "-q")
        (repository / "Resources/sample.epub").write_text("epub\n")
        commit = commit_all(repository)
        for index in range(4):
            git(repository, "worktree", "add", "-q", "--detach", str(base / str(index) / "example"), commit)
        locks = [os.open(base / f"{index}.lock", os.O_RDWR | os.O_CREAT, 0o644) for index in (2, 3)]
        try:
            for lock in locks: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(offload_host, "say"):
                # The positive control: while they are clean, the two free checkouts are claimed, each by a run
                # that leaves it changed.
                for index in (0, 1):
                    claimed, lock = offload_host.claim(base, 4, "example", wait=False)
                    os.close(lock)
                    self.assertEqual(claimed, index)
                    (base / str(index) / "example/Resources/sample.epub").write_text("rewritten by a run\n")
                with self.assertRaises(offload_host.Refusal) as caught:
                    offload_host.claim(base, 4, "example", wait=False)
        finally:
            for lock in locks: os.close(lock)
        self.assertTrue(caught.exception.busy)
        self.assertEqual(str(caught.exception), "2 of 4 checkouts of example are in use and 2 are passed over, "
                                                "changed by a run (sample.epub)")
        self.assertEqual(offload_host.unusable(4, "example", 3, [["a.txt", "b.txt"], ["b.txt", "c", "d"]]),
                         "3 of 4 checkouts of example are in use and 2 are passed over, changed by a run "
                         "(a.txt, b.txt, c and 1 more)")
        self.assertEqual(offload_host.changed_files(' M Resources/sample.epub\n?? scripts/__pycache__/\n'
                                                    'R  old.txt -> new/name.txt\n?? "with space.txt"\n'),
                         ["sample.epub", "__pycache__", "name.txt", "with space.txt"])

    def hold_slot(self, slot):
        """Hold a checkout slot's lock as a run does, with its record, and return what releases it."""
        base = self.checkout(slot).parents[1]
        base.mkdir(parents=True, exist_ok=True)
        lock = os.open(base / f"{slot}.lock", os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.pwrite(lock, json.dumps({"pid": 4242, "start": "Sat Nov 7 00:00:00 2026"}).encode(), 0)
        held = [lock]

        def release():
            if held: os.close(held.pop())
        self.addCleanup(release)
        return release

    def slot_dispatcher(self, *arguments, cleanup=None):
        """A dispatcher of its own, whose output goes to a file, and that file."""
        log = Path(tempfile.mkstemp(dir=self.temp.name, suffix=".log")[1])
        with log.open("wb") as output:
            process = subprocess.Popen([sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project),
                                        *arguments], stdout=output, stderr=subprocess.STDOUT, preexec_fn=host_isolation.default_signals)

        def stop():
            if process.poll() is None:
                process.terminate()
                process.wait(stretched(60))
        if cleanup is None: self.addCleanup(stop)
        else: cleanup.callback(stop)
        return process, log

    def await_condition(self, process, log, reached):
        deadline = time.monotonic() + stretched(120)
        while not reached() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(reached(), log.read_text())

    def slot_receipt(self, name="check"):
        return json.loads((self.project / ".build/queuekeeper/remote" / name / "source.json").read_text())

    def test_a_named_free_slot_is_taken_over_a_nearer_one_and_the_receipt_says_so(self):
        # Slot 0 holds the commit's own tree, so with no option a run takes it again.
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.slot_receipt()["result"]["slot"], 0)
        status, output, error = self.qk("remote", "run", "check", "--checkout-slot", "2")
        self.assertEqual(status, 0, output + error)
        receipt = self.slot_receipt()
        self.assertEqual(receipt["result"]["slot"], 2)
        named = receipt["checkoutSlot"]
        self.assertEqual((named["requested"], named["assigned"], named["path"]), (2, 2, str(self.checkout(2))))
        self.assertIsInstance(named["waitSeconds"], float)
        self.assertEqual(named["waitSeconds"], receipt["result"]["phases"]["claim"])
        self.assertIn(f"checkout slot 2, as requested, at {self.checkout(2)}", error)
        self.assertIn("slot 2: no checkout yet", error)
        # qk remote admit takes the option too, and runs its command there.
        command = [sys.executable, "-c", "import os; print('in', os.getcwd())"]
        status, output, error = self.qk("remote", "admit", "--checkout-slot", "3", "--", *command)
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.slot_receipt("admit")["checkoutSlot"]["assigned"], 3)
        self.assertIn(f"in {self.checkout(3).resolve()}", output)
        # The negative control: with no option, the nearest free slot, and a receipt with nothing of a request.
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        receipt = self.slot_receipt()
        self.assertEqual(receipt["result"]["slot"], 0)
        self.assertNotIn("checkoutSlot", receipt)
        self.assertNotIn("as requested", error)

    def test_a_named_busy_slot_is_waited_for_with_another_free_and_taken_once_released(self):
        release = self.hold_slot(1)
        process, log = self.slot_dispatcher("remote", "run", "check", "--checkout-slot", "1")
        said = "checkout slot 1 of example is in use, held by PID 4242, started Sat Nov 7 00:00:00 2026"
        self.await_condition(process, log, lambda: said in log.read_text())
        # Another slot is free the whole while, and is not taken: nothing is placed in any of them.
        self.assertIsNone(process.poll(), log.read_text())
        for slot in range(remote.CHECKOUTS):
            self.assertFalse(self.checkout(slot).exists(), slot)
        # Waiting holds no heavy-work slot of another Mac's. A process listing that a loaded Mac makes slow is logged
        # in the same folder (offload_host.log_slow_listing), which is a record, not a slot (vocaro/queuekeeper#303), and
        # so are the CPU samples that its readings keep there (offload_host.cpu_busy). The coordination
        # lock serializes checkout claims with maintenance and is not a heavy-work slot either.
        slots = Path(os.environ["FAKE_SLOTS"])
        logs = {offload_host.SLOW_LISTING_LOG, offload_host.PREVIOUS_SLOW_LISTING_LOG, offload_host.CPU_SAMPLES,
                "coordination.lock"}
        self.assertEqual(sorted(path.name for path in slots.glob("*") if path.name not in logs)
                         if slots.exists() else [], [])
        release()
        self.assertEqual(process.wait(stretched(120)), 0, log.read_text())
        named = self.slot_receipt()["checkoutSlot"]
        self.assertEqual((named["requested"], named["assigned"]), (1, 1))
        self.assertGreater(named["waitSeconds"], 0)
        self.assertTrue((self.checkout(1) / ".build/provisioned").exists())
        self.assertFalse(self.checkout(0).exists())

    def test_a_wait_for_a_named_slot_that_runs_out_is_busy_and_runs_nothing(self):
        self.hold_slot(1)
        status, output, error = self.qk("remote", "run", "check", "--checkout-slot", "1", "--checkout-wait", "1")
        self.assertEqual(status, resources.BUSY, output + error)
        said = " ".join(error.split())
        self.assertIn("queuekeeper: check not run on fake: fake did not take it: checkout slot 1 of example did not "
                      "come free in 1s, held by PID 4242", said)
        self.assertFalse(self.checkout(0).exists())
        self.assertFalse(self.checkout(1).exists())
        # Nor does it take the foreground to wait for the checkout: another Mac's record is never touched.
        status, output, error = self.qk("remote", "admit", "--foreground", "--checkout-slot", "1", "--checkout-wait",
                                         "0", "--", sys.executable, "-c", "pass")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("queuekeeper: the command not run on fake:", error)
        self.assertFalse(self.record_there.exists())
        # The negative control: with no option the same held slot is passed over for a free one, at once.
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.slot_receipt()["result"]["slot"], 0)

    def test_a_slot_that_does_not_exist_is_refused_before_anything_is_sent(self):
        for value in ("4", "99", "-1", "1.5", "two", "", "٢"):
            with self.subTest(value=value):
                status, output, error = self.qk("remote", "run", "check", "--checkout-slot", value)
                self.assertEqual(status, 2, output + error)
                self.assertIn(f"--checkout-slot {value} names no checkout: another Mac keeps slots 0 to 3", error)
        for wait in ("-1", "nan", "inf"):
            with self.subTest(wait=wait):
                status, output, error = self.qk("remote", "run", "check", "--checkout-slot", "1", "--checkout-wait", wait)
                self.assertEqual(status, 2, output + error)
                self.assertIn("--checkout-wait needs a number of seconds", error)
        status, output, error = self.qk("remote", "run", "check", "--checkout-wait", "5")
        self.assertEqual(status, 2, output + error)
        self.assertIn("add --checkout-slot", error)
        # The range is the pool's.
        with patch.object(remote, "CHECKOUTS", 2):
            status, output, error = self.qk("remote", "admit", "--checkout-slot", "2", "--", "true")
        self.assertEqual(status, 2, output + error)
        self.assertIn("slots 0 to 1", error)
        self.assertNotIn("remote: sending", error)
        self.assertFalse((self.home / remote.ROOT).exists())
        # The positive control: the top of the range is a slot.
        status, output, error = self.qk("remote", "run", "check", "--checkout-slot", "3")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.slot_receipt()["result"]["slot"], 3)

    def test_a_named_slot_with_changes_is_refused_and_no_other_stands_in(self):
        self.assertEqual(self.qk("remote", "run", "check", "--checkout-slot", "1")[0], 0)
        left = self.checkout(1) / "left.txt"
        left.write_text("a run left this\n")
        status, output, error = self.qk("remote", "run", "check", "--checkout-slot", "1", "--checkout-wait", "600")
        self.assertEqual(status, 2, output + error)
        self.assertIn(f"checkout slot 1 of example, {self.checkout(1)}, has changes a run left:", error)
        self.assertIn("?? left.txt", error)
        self.assertIn(f"worktree remove --force {self.checkout(1)}", error)
        self.assertNotIn("not run on another Mac", error)
        self.assertTrue(left.exists())
        self.assertFalse(self.checkout(0).exists())
        # The negative control: with no option a checkout with changes is passed over, and a run goes to another.
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"passing over {self.checkout(1)}", error)
        self.assertEqual(self.slot_receipt()["result"]["slot"], 0)

    def test_automatic_checkout_selection_retries_past_a_dirty_checkout(self):
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.slot_receipt()["result"]["slot"], 0)
        left = self.checkout(0) / "left.txt"
        left.write_text("a run left this\n")
        release = self.hold_slot(1)
        for slot in range(2, remote.CHECKOUTS):
            self.hold_slot(slot)

        process, log = self.slot_dispatcher("remote", "run", "check")
        # The checkout a run left changed is passed over, not busy, and the wait says so (vocaro/queuekeeper#44).
        waiting = (f"{remote.CHECKOUTS - 1} of {remote.CHECKOUTS} checkouts of example are in use and 1 is passed "
                   "over, changed by a run (left.txt)")
        self.await_condition(process, log, lambda: waiting in log.read_text())
        release()
        self.assertEqual(process.wait(stretched(120)), 0, log.read_text())
        self.assertEqual(self.slot_receipt()["result"]["slot"], 1)
        self.assertEqual(log.read_text().count(f"passing over {self.checkout(0)}"), 1)
        self.assertEqual(left.read_text(), "a run left this\n")

    def test_two_requests_for_one_slot_run_there_in_turn(self):
        settings = self.project / "queuekeeper.json"
        project = json.loads(settings.read_text())
        # Fails if the other request's run is in the checkout, and holds it until the test says so.
        project["lanes"]["turn"] = {"resource": "self", "command": [sys.executable, "-c", (
            "import os, pathlib, time\n"
            "held = os.open('.build/turn.running', os.O_CREAT | os.O_EXCL)\n"
            "go = pathlib.Path('.build/turn.go')\n"
            f"deadline = time.monotonic() + {stretched(120)}\n"
            "while not go.exists() and time.monotonic() < deadline: time.sleep(0.05)\n"
            "os.close(held); os.unlink('.build/turn.running'); print('Ran 1 tests')\n")]}
        settings.write_text(json.dumps(project))
        commit_all(self.project)
        running = self.checkout(1) / ".build/turn.running"
        first, first_log = self.slot_dispatcher("remote", "run", "turn", "--checkout-slot", "1")
        self.await_condition(first, first_log, running.exists)
        second, second_log = self.slot_dispatcher("remote", "run", "turn", "--checkout-slot", "1")
        self.await_condition(second, second_log, lambda: "checkout slot 1 of example is in use, held by PID"
                             in second_log.read_text())
        self.assertIsNone(second.poll(), second_log.read_text())
        self.assertFalse(self.checkout(0).exists())
        (self.checkout(1) / ".build/turn.go").touch()
        self.assertEqual(first.wait(stretched(120)), 0, first_log.read_text())
        self.assertEqual(second.wait(stretched(120)), 0, second_log.read_text())
        for log in (first_log, second_log):
            self.assertIn(f"checkout slot 1, as requested, at {self.checkout(1)}", log.read_text())
        self.assertFalse(self.checkout(2).exists())

    def test_a_stop_while_waiting_for_a_named_slot_ends_the_wait_and_runs_nothing(self):
        self.hold_slot(1)
        process, log = self.slot_dispatcher("remote", "run", "check", "--checkout-slot", "1")
        self.await_condition(process, log, lambda: "checkout slot 1 of example is in use" in log.read_text())
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(stretched(60)), -signal.SIGTERM, log.read_text())
        self.assertIn("asking fake to stop the run", log.read_text())
        receipt = self.slot_receipt()
        self.assertTrue(receipt["result"]["stopped"])
        self.assertIsNone(receipt["result"]["exitStatus"])
        self.assertEqual((receipt["checkoutSlot"]["requested"], receipt["checkoutSlot"]["assigned"]), (1, None))
        self.assertFalse(self.checkout(1).exists())
        self.assertFalse(self.checkout(0).exists())

    def stand_in_foreground(self, waiter=None):
        """Keep the real foreground reservation and replace only desktop and VoiceOver I/O."""
        waited = f"    Path({str(waiter)!r}).write_text(str(os.getpid()))\n" if waiter is not None else ""
        # A waiter looks at the holder's record every POLL seconds, 10, so a test that cancels it or releases the
        # holder waited out up to that long each time (vocaro/queuekeeper#493). The Macs read the copy's text.
        path = self.toolkit / "plugins/mac-desktop/src/queuekeeper_mac_desktop/foreground.py"
        source = path.read_text()
        if "\nPOLL = 10\n" not in source: raise AssertionError(f"{path} no longer says POLL = 10")
        path.write_text(source.replace("\nPOLL = 10\n", f"\nPOLL = {round(stretched(0.3), 1)}\n", 1))
        with path.open("a") as fixture:
            fixture.write("\ndef problems():\n    from pathlib import Path\n"
                          f"{waited}    return []\n"
                          "front = lambda: None\n")
        with (self.toolkit / "plugins/apple/src/queuekeeper_apple/voiceover/state.py").open("a") as fixture:
            fixture.write("\n@contextlib.contextmanager\ndef preserved(*args, **kwargs):\n    yield\n")
        with (self.toolkit / "plugins/mac-desktop/src/queuekeeper_mac_desktop/lane.py").open("a") as fixture:
            fixture.write("\nForeground.guarded_alerts = lambda *args, **kwargs: None\n"
                          "Foreground.cleared_notifications = lambda *args, **kwargs: None\n")
        commit_all(self.toolkit)
        record = devices.Record(self.record_there)
        record.defer(offload_host.mac_name())
        # The other Mac takes foreground work, by its own settings (vocaro/queuekeeper#211).
        self.mac_settings("FAKE_SLOTS", takes={"foreground": True})
        return record

    def test_a_foreground_dispatch_can_be_canceled_while_waiting_without_touching_the_holder(self):
        waiter = Path(self.temp.name) / "foreground-waiter.pid"
        record = self.stand_in_foreground(waiter)
        marker = self.checkout(1) / ".build/foreground-command-started"
        command = [sys.executable, "-c", "from pathlib import Path; "
                   "Path('.build/foreground-command-started').touch()"]
        # Cancellation is the regression. The same dispatch subsequently taking the released lease
        # is the independent positive control; neither uses the real foreground on any Mac.
        for cancel in (True, False):
            with self.subTest(cancel=cancel):
                old = record.entry(devices.FOREGROUND) or {}
                held = record.reserve(devices.FOREGROUND, owner="other foreground run",
                                      revision=old.get("revision", 0), purpose="fixture holder",
                                      release_by=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
                process, log = self.slot_dispatcher("remote", "admit", "--foreground", "--checkout-slot", "1",
                                                    "--", *command)
                self.await_condition(process, log, lambda: f"waiting for {offload_host.mac_name()}'s foreground, held by "
                                     "other foreground run" in log.read_text())
                waiter_pid = int(waiter.read_text())
                self.assertEqual(record.entry(devices.FOREGROUND), held)
                self.assertFalse(marker.exists())
                self.assertFalse(Path(os.environ["FAKE_GATE"] + ".warm-push-guard").exists())
                if cancel:
                    process.send_signal(signal.SIGTERM)
                    self.assertEqual(process.wait(stretched(60)), -signal.SIGTERM, log.read_text())
                    self.assertIn("asking fake to stop the run", log.read_text())
                    self.assertTrue(self.slot_receipt("admit")["result"]["stopped"])
                    self.assertEqual(record.entry(devices.FOREGROUND), held)
                    self.assertFalse(marker.exists())
                else:
                    record.release(devices.FOREGROUND, owner="other foreground run", revision=held["revision"],
                                   outcome="fixture done", restoration="fixture checked", frontmost="restored")
                    self.assertEqual(process.wait(stretched(120)), 0, log.read_text())
                    self.assertTrue(marker.exists())
                    self.assertEqual(record.entry(devices.FOREGROUND)["state"], "released")
                with self.assertRaises(ProcessLookupError): os.kill(waiter_pid, 0)
                # The canceled waiter and the completed control both release their checkout.
                lock = os.open(self.checkout(1).parents[1] / "1.lock", os.O_RDWR)
                try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally: os.close(lock)
                if cancel:
                    record.release(devices.FOREGROUND, owner="other foreground run", revision=held["revision"],
                                   outcome="fixture done", restoration="fixture checked", frontmost="restored")

    def test_foreground_admit_without_a_device_collects_the_same_run_after_a_drop(self):
        record = self.stand_in_foreground()
        marker = self.checkout(0) / ".build/foreground-command-started"
        connections = Path(self.temp.name) / "foreground-connections"
        completion = "foreground command finished after the drop"
        command = ("from pathlib import Path; import time\n"
                   f"marker = Path({str(marker)!r})\n"
                   "marker.parent.mkdir(exist_ok=True)\n"
                   "with marker.open('x'): pass\n"
                   "dropped = marker.with_suffix('.dropped')\n"
                   f"deadline = time.monotonic() + {stretched(60)}\n"
                   "while not dropped.exists() and time.monotonic() < deadline: time.sleep(0.05)\n"
                   "assert dropped.exists(), 'the fake SSH connection did not drop'\n"
                   # The foreground announcement prints the command itself before it runs.
                   "print('foreground command finished', 'after the drop')\n")
        with self.dropping(marker, FAKE_CONNECTIONS=str(connections)):
            status, output, error = self.qk("remote", "admit", "--foreground", "--checkout-slot", "0",
                                            "--time-limit", str(stretched(60)), "--", sys.executable, "-c", command)
        self.assertEqual(status, 0, output + error)
        self.assertEqual(output.splitlines().count(completion), 1, output)
        kept = self.project / ".build/queuekeeper/remote/admit/output.log"
        self.assertEqual(kept.read_text().splitlines().count(completion), 1)
        self.assertIn("the connection to fake ended. Reconnecting to collect the run's result", error)
        receipt = self.slot_receipt("admit")
        self.assertGreaterEqual(receipt["connection"]["reconnections"], 1)
        self.assertEqual(receipt["connection"]["reconnections"], len(connections.read_text().splitlines()))
        self.assertEqual(receipt["result"]["exitStatus"], 0)
        self.assertFalse(receipt["result"]["stopped"])
        self.assertEqual(record.entry(devices.FOREGROUND)["state"], "released")
        self.assertFalse(Path(os.environ["FAKE_GATE"] + ".warm-push-guard").exists())
        self.assertEqual(self.journals(), [])

    @patch.object(remote, "CHECKOUTS", 2)
    def test_work_on_the_farm_mac_leaves_no_bytecode_in_its_checkout(self):
        # The project's .gitignore names no __pycache__, as many projects' do not.
        (self.project / "scripts").mkdir()
        (self.project / "scripts/helper.py").write_text("NAME = 'helper'\n")
        commit_all(self.project)
        command = json.loads((self.project / "queuekeeper.json").read_text())["lanes"]["imports"]["command"]
        results = lambda name: self.project / ".build/queuekeeper/remote" / name
        slot = lambda name: json.loads((results(name) / "source.json").read_text())["result"]["slot"]
        # A lane's output is in its log, and a command's in its output.
        for operation, name, said in [(["run", "imports"], "imports", "run.log"),
                                      (["admit", "--", *command], "admit", "output.log")]:
            with self.subTest(operation):
                status, output, error = self.qk("remote", *operation)
                self.assertEqual(status, 0, output + error)
                self.assertIn(f"bytecode aside in {self.home / offload_host.BYTECODE_CACHE}",
                              (results(name) / said).read_text())
                self.assertNotIn("passing over", output)
                self.assertEqual(slot(name), 0)
                self.assertFalse((self.checkout(0) / "scripts/__pycache__").exists())
                self.assertEqual(git(self.checkout(0), "status", "--porcelain", "--untracked-files=all"), "")
        # The negative control: another Mac that lets the work's Python write bytecode leaves it in the
        # checkout, and the next run passes that checkout over.
        sent = Path(self.temp.name) / "offload_host.py"
        text = Path(offload_host.__file__).read_text()
        sent.write_text(text.replace('environment.setdefault("PYTHONPYCACHEPREFIX", ', 'environment.setdefault("UNUSED", ', 1))
        self.assertNotEqual(sent.read_text(), text)
        with patch.object(remote.offload_host, "__file__", str(sent)):
            status, output, error = self.qk("remote", "run", "imports")
        self.assertEqual(status, 0, output + error)
        self.assertIn("bytecode on", (results("imports") / "run.log").read_text())
        self.assertTrue(list((self.checkout(0) / "scripts/__pycache__").glob("helper.*.pyc")))
        status, output, error = self.qk("remote", "run", "imports")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"passing over {self.checkout(0)}, which a run left with changes:", error)
        self.assertIn("?? scripts/__pycache__/", error)
        self.assertEqual(slot("imports"), 1)

    def test_a_stop_ends_the_farm_mac_run_and_releases_its_checkout_and_admission(self):
        command = [sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project), "remote", "run",
                   "resident"]
        marker = self.checkout(0) / ".build/resident.pid"
        root = self.home / remote.ROOT
        results = self.project / ".build/queuekeeper/remote"
        guard = Path(os.environ["FAKE_GATE"] + ".warm-push-guard")
        # The send, checkout and provisioning can all be working long before the lane has a PID.
        progress = waiting.files(root / "repositories", self.checkout(0), results)
        with tempfile.TemporaryFile() as log:
            dispatcher = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, preexec_fn=host_isolation.default_signals)
            lane = None
            try:
                def ready():
                    return marker.exists() and marker.read_text().strip().isdigit()

                waiting.wait_until(lambda: ready() or dispatcher.poll() is not None, progress, stall=60)
                if not ready():
                    log.seek(0)
                    self.fail(f"resident lane did not start: {log.read().decode()}")
                lane = int(marker.read_text())
                os.kill(lane, 0)
                self.assertTrue(guard.exists(), "the run took no admission")
                dispatcher.send_signal(signal.SIGTERM)
                dispatcher.wait(timeout=stretched(60))
                log.seek(0)
                output = log.read().decode()
                self.assertEqual(dispatcher.returncode, -signal.SIGTERM, output)
                self.assertIn("asking fake to stop the run", output)
                with self.assertRaises(ProcessLookupError):
                    os.kill(lane, 0)
                lane = None
                receipt = json.loads((results / "resident/source.json").read_text())
                self.assertTrue(receipt["result"]["stopped"])
                self.assertEqual(receipt["result"]["stopReason"], "the dispatcher asked to stop the run")
                self.assertIn("stopped (the dispatcher asked to stop the run); results in", output)
                lock = os.open(root / "checkouts/example/0.lock", os.O_RDWR)
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(lock)
                self.assertFalse(guard.exists())
            finally:
                if dispatcher.poll() is None:
                    dispatcher.terminate()
                    try:
                        dispatcher.wait(timeout=stretched(60))
                    except subprocess.TimeoutExpired:
                        dispatcher.kill()
                        dispatcher.wait(timeout=stretched(60))
                self.reap(lane)

    def test_a_signal_to_the_run_supervisor_does_not_claim_an_ssh_stop(self):
        with self.resident(kill=False) as (lane, dispatcher):
            supervisor = subprocess.check_output(["ps", "-o", "ppid=", "-p", str(lane)], text=True)
            os.kill(int(supervisor), signal.SIGTERM)
            output = dispatcher.communicate(timeout=stretched(60))[0].decode()
            self.assertEqual(dispatcher.returncode, 128 + signal.SIGTERM, output)
            receipt = json.loads((self.project / ".build/queuekeeper/remote/resident/source.json").read_text())
            self.assertFalse(receipt["result"]["stopped"])
            reason = "the run process exited by SIGTERM (sender unknown)"
            self.assertEqual(receipt["result"]["stopReason"], reason)
            self.assertIn(f"exit {-signal.SIGTERM} ({reason}); results in", output)

    def test_dispatch_reports_an_orphan_run_but_omits_the_shared_adb_server(self):
        # The fake host's census, which setUp gave it, is what these listings rewrite.
        ps, lsof = self.tools / "ps.txt", self.tools / "lsof.txt"
        launchd = ps.read_text()

        settings = self.project / "queuekeeper.json"
        project = json.loads(settings.read_text())
        # The lane records its actual PID and the queuekeeper process supervising it, together.
        project["lanes"]["linger"]["command"] = [sys.executable, "-c",
            "import os, pathlib, time; marker = pathlib.Path('.build/linger.partial'); "
            "marker.write_text(f'{os.getpid()} {os.getppid()}'); "
            "marker.rename('.build/linger.processes'); time.sleep(3600)"]
        settings.write_text(json.dumps(project))
        self.commit = commit_all(self.project)
        command = [sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project), "remote", "run",
                   "linger"]
        dispatcher = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        marker = self.checkout(0) / ".build/linger.processes"
        lane = supervisor = None
        try:
            deadline = time.monotonic() + stretched(60)
            while not marker.exists() and dispatcher.poll() is None and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertTrue(marker.exists(), dispatcher.stdout.read().decode() if dispatcher.poll() is not None else "")
            lane, supervisor = map(int, marker.read_text().split())
            record = json.loads((self.home / remote.ROOT / "checkouts/example/0.lock").read_text())
            self.assertEqual(record["start"], resources.process_start(record["pid"]))
            checkout = self.checkout(0).resolve()
            uid, start = os.getuid(), record["start"]
            lane_row = f"{lane} {supervisor} {uid} {start} python3 -c linger\n"
            command = f"python3 bin/qk --project {checkout} run --here linger"
            lsof.write_text(f"p{supervisor}\nn{checkout}\n")
            ps.write_text(launchd + f"{record['pid']} 1 {uid} {start} python3 offload_host.py\n"
                          + f"{supervisor} {record['pid']} {uid} {start} {command}\n" + lane_row)
            # A self lane takes no admission: its live run, which the checkout's slot lock records, accounts for it.
            census, missing = remote.leftover_census("fake")
            self.assertIsNone(missing)
            self.assertEqual(census["leftovers"], [])

            # Kill the dispatcher there. The surviving queuekeeper process now belongs to launchd.
            # The account's adb daemon shares its checkout but should never appear in dispatch output.
            adb_pid = 105001  # Larger than macOS's highest PID.
            adb_command = "adb -L tcp:5037 fork-server server --reply-fd 4"
            os.kill(record["pid"], signal.SIGKILL)
            dispatcher.communicate(timeout=stretched(60))
            ps.write_text(launchd + f"{supervisor} 1 {uid} {start} {command}\n" + lane_row
                          + f"{adb_pid} 1 {uid} {start} {adb_command}\n")
            lsof.write_text(f"p{supervisor}\nn{checkout}\np{adb_pid}\nn{checkout}\n")
            census, missing = remote.leftover_census("fake")
            self.assertIsNone(missing)
            self.assertEqual([row["pid"] for row in census["leftovers"]], [supervisor], census)
            row = census["leftovers"][0]
            self.assertIn("run --here linger", row["command"])
            self.assertEqual((row["place"], row["path"]), ("checkout", str(checkout)))
            self.assertIn(lane, [descendant["pid"] for descendant in row["descendants"]])
            # The next run is told before its work is sent, and runs; nothing is stopped.
            status, output, error = self.qk("remote", "run", "check")
            self.assertEqual(status, 0, output + error)
            self.assertIn("remote: fake runs 1 process left over from runs, which no live run or admission there "
                          "accounts for. These are still running. A session may stop a process", error)
            self.assertIn("after independently proving it belongs to ended work and no active run or shared service "
                          "depends on it", error)
            self.assertIn("Retain identity, start time, command line, ownership and dependency evidence", error)
            self.assertIn("Recheck identity and ownership immediately before stopping and report the action and outcome", error)
            self.assertIn("If attribution or dependencies remain uncertain, ask the owner before stopping", error)
            self.assertIn(f"remote: on fake, did not stop PID {supervisor}", error)
            self.assertIn(f"remote:   PID {supervisor}, parent 1, started {row['start']}, has written", error)
            self.assertNotIn(adb_command, error)
            self.assertNotIn(f"PID {adb_pid}", error)
            self.assertLess(error.index("left over from runs"), error.index("check at"))
            self.assertEqual(git(self.checkout(1), "rev-parse", "HEAD"), self.commit)
            os.kill(lane, 0)
            os.kill(supervisor, 0)
        finally:
            for pid in (lane, supervisor):
                if pid is not None:
                    with contextlib.suppress(ProcessLookupError): os.kill(pid, signal.SIGKILL)
            if dispatcher.poll() is None: dispatcher.kill()
            dispatcher.communicate()

    def dropping(self, marker, **more):
        """The environment of a dispatch whose connection is lost once the file marker exists (DROPPER)."""
        real, ssh = self.tools / "fake-ssh", self.tools / "ssh"
        if not real.exists():
            ssh.rename(real)
            ssh.write_text(DROPPING_SSH)
            host_isolation.executable(ssh)
            (self.tools / "drop.py").write_text(DROPPER)
        return patch.dict(os.environ, {"FAKE_SSH_REAL": str(real), "FAKE_DROPPER": str(self.tools / "drop.py"),
                                       "FAKE_PYTHON": sys.executable, "FAKE_DROP": str(marker), **more})

    def journals(self):
        """What another Mac keeps of runs that are not yet collected."""
        directory = self.home / remote.ROOT / offload_host.JOURNALS
        return sorted(path.name for path in directory.iterdir()) if directory.exists() else []

    def all_ended(self, *pids):
        for pid in pids:
            deadline = time.monotonic() + stretched(60)
            while time.monotonic() < deadline:
                try: os.kill(pid, 0)
                except ProcessLookupError: break
                time.sleep(0.1)
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def runner(self):
        """The PID of offload_host.py, which claimed the checkout and ends once the run there has left its admission."""
        return json.loads((self.home / remote.ROOT / "checkouts/example/0.lock").read_text())["pid"]

    @staticmethod
    def reap(*pids):
        for pid in pids:
            if pid is not None:
                with contextlib.suppress(ProcessLookupError): os.kill(pid, signal.SIGKILL)

    def outlasting(self, lane):
        """Run lane, whose connection is lost once it has started, and return its status, output and error, and how
        many connections collected it."""
        marker = self.checkout(0) / ".build/outlast.pid"
        connections = Path(self.temp.name) / "connections"
        with self.dropping(marker, FAKE_CONNECTIONS=str(connections)):
            status, output, error = self.qk("remote", "run", lane)
        return status, output, error, len(connections.read_text().splitlines()) if connections.exists() else 0

    def test_a_lane_that_passes_after_its_connection_is_lost_is_collected_as_passed(self):
        status, output, error, connections = self.outlasting("outlast")
        self.assertEqual(status, 0, output + error)
        self.assertGreaterEqual(connections, 1)
        self.assertIn("remote: the connection to fake ended. Reconnecting to collect the run's result", error)
        results = self.project / ".build/queuekeeper/remote/outlast"
        log = (results / "run.log").read_text()
        # Each line once: what came before the connection was lost is not repeated when the journal is replayed.
        for line in ("before the drop", "after the drop", "Ran 2 tests"):
            self.assertEqual(log.count(line), 1, log)
        placed = f"example at {self.commit[:12]}"
        self.assertEqual((results / "output.log").read_text().count(placed), 1)
        self.assertEqual(error.count(placed), 1, error)
        receipt = json.loads((results / "source.json").read_text())
        self.assertEqual((receipt["result"]["exitStatus"], receipt["result"]["stopped"]), (0, False))
        self.assertEqual(receipt["result"]["receipt"]["project"]["revision"], self.commit)
        self.assertEqual((receipt["connection"]["ssh"], receipt["connection"]["reconnections"]), (255, connections))
        self.assertIs(receipt["result"]["detached"]["overran"], False)
        # What the lane wrote only after the connection was lost came back, whole.
        self.assertEqual((results / "results/note.txt").read_text(), "after")
        self.assertEqual(self.qk("remote", "passed", "outlast")[0], 0)
        # Collected, so nothing stays on another Mac.
        self.assertEqual(self.journals(), [])

    def test_a_lane_that_fails_after_its_connection_is_lost_is_collected_as_failed(self):
        status, output, error, _ = self.outlasting("outlast-failing")
        self.assertEqual(status, 5, output + error)
        results = self.project / ".build/queuekeeper/remote/outlast-failing"
        self.assertEqual(json.loads((results / "source.json").read_text())["result"]["exitStatus"], 5)
        self.assertIn("after the drop", (results / "run.log").read_text())
        self.assertEqual(self.qk("remote", "passed", "outlast-failing")[0], 1)

    def test_a_connection_that_stays_up_collects_nothing_and_leaves_no_journal(self):
        # The negative control: no connection is lost, so none is made to collect the run.
        connections = Path(self.temp.name) / "connections"
        with self.dropping(self.home / "never", FAKE_CONNECTIONS=str(connections)):
            status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertFalse(connections.exists())
        self.assertNotIn("the connection to fake ended", error)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/check/source.json").read_text())
        self.assertNotIn("connection", receipt)
        self.assertNotIn("detached", receipt["result"])
        self.assertEqual(self.journals(), [])

    def test_a_lane_past_its_own_timeout_after_its_connection_is_lost_is_stopped_and_collected_unmeasured(self):
        lane = None
        try:
            status, output, error, _ = self.outlasting("outlast-overdue")
            lane = int((self.checkout(0) / ".build/outlast.pid").read_text())
            self.assertEqual(status, lane_results.UNMEASURED, output + error)
            self.all_ended(lane)
            self.assertEqual(self.qk("remote", "passed", "outlast-overdue")[0], 1)
        finally:
            self.reap(lane)

    def test_a_hung_lane_is_stopped_at_its_bound_with_nobody_attending_and_is_no_pass(self):
        marker, lane = self.checkout(0) / ".build/linger.pid", None
        try:
            with self.dropping(marker), patch.object(remote, "detached_seconds", return_value=1):
                status, output, error = self.qk("remote", "run", "linger")
            lane = int(marker.read_text())
            self.assertNotEqual(status, 0, output + error)
            receipt = json.loads((self.project / ".build/queuekeeper/remote/linger/source.json").read_text())
            self.assertTrue(receipt["result"]["stopped"])
            self.assertIs(receipt["result"]["detached"]["overran"], True)
            self.assertEqual(receipt["result"]["stopReason"], "the run outlasted its 1 s unattended bound")
            self.assertEqual(receipt["result"]["detached"]["limit"], 1)
            self.assertIn("the run outlasted the 1 s it may run with nobody attending", error)
            self.all_ended(lane)
            self.assertEqual(self.qk("remote", "passed", "linger")[0], 1)
        finally:
            self.reap(lane)

    def test_a_stop_after_the_connection_is_lost_reaches_the_run_over_the_next_connection(self):
        marker = self.checkout(0) / ".build/slow.pid"
        connections = Path(self.temp.name) / "connections"
        with self.dropping(marker, FAKE_CONNECTIONS=str(connections)):
            dispatcher = subprocess.Popen([sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project),
                                           "remote", "run", "slow"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                          preexec_fn=host_isolation.default_signals)
        lane = None
        try:
            deadline = time.monotonic() + stretched(60)
            while not connections.exists() and dispatcher.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(connections.exists(), dispatcher.stdout.read().decode() if dispatcher.poll() is not None else "")
            lane = int(marker.read_text())
            dispatcher.send_signal(signal.SIGTERM)
            output = dispatcher.communicate(timeout=stretched(60))[0].decode()
            self.assertEqual(dispatcher.returncode, -signal.SIGTERM, output)
            self.all_ended(lane)
            receipt = json.loads((self.project / ".build/queuekeeper/remote/slow/source.json").read_text())
            self.assertTrue(receipt["result"]["stopped"])
            reason = "a stop was requested for the dispatch journal"
            self.assertEqual(receipt["result"]["stopReason"], reason)
            self.assertIn(f"stopped ({reason}); results in", output)
        finally:
            self.reap(lane)
            if dispatcher.poll() is None: dispatcher.kill()
            dispatcher.communicate()

    def test_a_run_no_later_connection_reaches_is_unmeasured_says_where_it_is_and_stops_at_its_bound(self):
        # As on 2026-10-26, when the dispatching Mac slept for five minutes with a run under way there, had
        # another Mac then stayed out of reach.
        marker = self.checkout(0) / ".build/linger.pid"
        lane = None
        try:
            # Read before the connection that prepares another Mac, at the dispatch, and once it is lost.
            with self.dropping(marker, FAKE_NO_RECONNECT="1"), \
                    patch.object(remote, "asleep", side_effect=[1000.0, 1000.0, 1300.0]), \
                    patch.object(remote, "detached_seconds", return_value=1), \
                    patch.object(remote, "REATTACH_PAUSE", 0.1), patch.object(remote, "REATTACH_GRACE", 1):
                status, output, error = self.qk("remote", "run", "linger")
            lane = int(marker.read_text())
            self.assertEqual(status, lane_results.UNMEASURED, output + error)
            self.assertRegex(error, r"queuekeeper: No result from fake \(ssh exited 255: Timeout, server fake not responding\.\); "
                                    r"dispatched at \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC and lost at \d{4}-\d\d-\d\d "
                                    r"\d\d:\d\d:\d\d UTC, and this Mac slept for 300 s of that\. The run is unmeasured: no "
                                    r"later connection collected it\. Its status on fake is unknown\. It may continue until "
                                    rf"its unattended bound\. Look for its journal in ~/{re.escape(remote.ROOT)}/{offload_host.JOURNALS}/")
            results = self.project / ".build/queuekeeper/remote/linger"
            self.assertIn("Timeout, server fake not responding.", (results / "output.log").read_text())
            self.assertFalse((results / "source.json").exists())
            self.assertEqual(self.qk("remote", "passed", "linger")[0], 1)
            # Nobody attends it, so another Mac stopped the run at its bound.
            self.all_ended(lane, self.runner())
        finally:
            self.reap(lane)

    def test_a_run_whose_process_there_ended_with_no_result_is_unmeasured(self):
        marker = self.checkout(0) / ".build/linger.pid"
        lane = None
        try:
            with self.dropping(marker, FAKE_KILL_RUNNER=str(self.home / remote.ROOT / "checkouts/example/0.lock")):
                status, output, error = self.qk("remote", "run", "linger")
            lane = int(marker.read_text())
            self.assertEqual(status, lane_results.UNMEASURED, output + error)
            self.assertIn("the connection to fake ended. Reconnecting to collect the run's result", error)
            self.assertIn("The run is unmeasured: it ended on fake and left no result in ", error)
            self.assertFalse((self.project / ".build/queuekeeper/remote/linger/source.json").exists())
            self.assertEqual(self.qk("remote", "passed", "linger")[0], 1)
        finally:
            # The queuekeeper that ran the lane outlived the process killed above, and writes in the checkout until it ends.
            parent = subprocess.run(["ps", "-o", "ppid=", "-p", str(lane)], capture_output=True, text=True).stdout.strip() \
                if lane is not None else ""
            self.reap(int(parent) if parent else None, lane)
            if parent: self.all_ended(int(parent))

    def test_a_run_that_carries_a_device_reservation_stops_with_its_connection(self):
        # This Mac's record holds the reservation and its run's process: a run going on there would use a
        # device this Mac's record has as an orphan.
        self.hold()
        marker = self.checkout(0) / ".build/leased.pid"
        command = ("import os, pathlib, time; pathlib.Path('.build').mkdir(exist_ok=True); "
                   "part = pathlib.Path('.build/leased.part'); part.write_text(str(os.getpid())); "
                   "part.rename('.build/leased.pid'); time.sleep(600)")
        lane = None
        connections = Path(self.temp.name) / "connections"
        try:
            with self.dropping(marker, FAKE_CONNECTIONS=str(connections)):
                status, output, error = self.qk("remote", "admit", "--device", "iPhone", "--device-owner", "session-a",
                                                 "--", sys.executable, "-c", command)
            lane = int(marker.read_text())
            self.assertEqual(status, lane_results.UNMEASURED, output + error)
            self.assertIn("The run is unmeasured, and fake stops it once its end of the connection closes.", error)
            self.assertFalse(connections.exists())
            self.all_ended(lane, self.runner())
            self.assertEqual(self.journals(), [])
        finally:
            self.reap(lane)

    def test_a_connection_that_takes_no_bytes_does_not_hold_up_the_run(self):
        blocked, written = threading.Event(), threading.Event()
        def hang(_data):
            written.set()
            blocked.wait(stretched(60))
        with patch.object(offload_host, "write_all", hang):
            journal = offload_host.Journal(Path(self.temp.name) / "journal", 60)
            self.addCleanup(blocked.set)
            with patch.object(offload_host, "_journal", journal):
                frames = 2000
                for number in range(frames): offload_host.emit(b"O", b"%d" % number)
            self.assertEqual(len(journal.path.read_bytes().splitlines()), frames)
            # Sent to a connection that has taken nothing back.
            self.assertTrue(written.wait(stretched(30)))
            self.assertTrue(journal.pumping.is_alive())
            journal.closed.set()
            journal.more.set()
            blocked.set()
            journal.pumping.join(stretched(30))

    def test_a_lane_that_ignores_the_stop_at_its_bound_is_killed(self):
        self.addCleanup(offload_host._stop.clear)
        self.addCleanup(offload_host._overran.clear)
        directory = Path(self.temp.name)
        ready = directory / "ignoring"
        child = ("import pathlib, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                 f"pathlib.Path({str(ready)!r}).touch(); time.sleep(600)")
        def stop():
            deadline = time.monotonic() + stretched(60)
            while not ready.exists() and time.monotonic() < deadline: time.sleep(0.02)
            offload_host._overran.set()
            offload_host._stop.set()
        thread = threading.Thread(target=stop)
        thread.start()
        lock = os.open(directory / "slot.lock", os.O_CREAT | os.O_RDWR)
        self.addCleanup(os.close, lock)
        with patch.object(offload_host, "emit"), patch.object(offload_host, "OVERRUN_KILL_SECONDS", 0.2):
            status = offload_host.step([sys.executable, "-c", child], directory, dict(os.environ), lock, None)
        thread.join()
        self.assertEqual(status, -signal.SIGKILL)

    def assert_stopped_and_slot_free(self, lane, slot=0):
        """The lane has ended, and another Mac holds neither its checkout's slot nor its admission for it."""
        # The run ending is the stop's last step, so each is waited for.
        lock = os.open(self.home / remote.ROOT / f"checkouts/example/{slot}.lock", os.O_RDWR)
        guard, free = Path(os.environ["FAKE_GATE"] + ".warm-push-guard"), False
        deadline = time.monotonic() + stretched(60)
        try:
            while time.monotonic() < deadline and not free:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    free = True
                except BlockingIOError:
                    time.sleep(0.1)
        finally:
            os.close(lock)
        self.assertTrue(free, "another Mac still holds the checkout's slot")
        self.all_ended(lane)
        deadline = time.monotonic() + stretched(60)
        while guard.exists() and time.monotonic() < deadline: time.sleep(0.1)
        self.assertFalse(guard.exists(), "the run left its admission entry")

    def read_pid(self, marker, dispatcher):
        """The PID the lane writes to marker, once it has, or a failure once its dispatcher exits or stops moving.

        The send, checkout and provisioning can all be working long before the lane has a PID. A 60 s deadline
        stretched once, as the wait began, kept the factor of a moment before the load rose and ran out at a load
        of 862 with the dispatcher still working (vocaro/queuekeeper#370), so the wait bounds a stall instead,
        watching the sends, the checkout and the lane's results, with a stretch read again at each look."""
        def ready():
            return marker.exists() and marker.read_text().strip().isdigit()

        progress = waiting.files(self.home / remote.ROOT / "repositories", self.checkout(0),
                                 self.project / ".build/queuekeeper/remote")
        waiting.wait_until(lambda: ready() or dispatcher.poll() is not None, progress, stall=60, interval=0.05)
        if not ready():
            self.fail("the resident lane did not start: " + (dispatcher.stdout.read().decode()
                                                             if dispatcher.poll() is not None else "no lane"))
        return int(marker.read_text())

    def records(self):
        directory = remote.dispatch_records()
        return sorted(directory.glob("*.json")) if directory.exists() else []

    @contextlib.contextmanager
    def resident(self, kill=True):
        """A resident lane running on another Mac under a dispatcher in a process of its own, killed as a crash
        kills it unless kill is false, and the lane's PID."""
        marker = self.checkout(0) / ".build/resident.pid"
        dispatcher = subprocess.Popen([sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project),
                                       "remote", "run", "resident"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        lane = None
        try:
            lane = self.read_pid(marker, dispatcher)
            self.assertEqual(len(self.records()), 1)
            self.assertTrue(Path(os.environ["FAKE_GATE"] + ".warm-push-guard").exists(), "the run took no admission")
            if kill:
                dispatcher.kill()
                dispatcher.communicate(timeout=stretched(60))
            yield lane, dispatcher
        finally:
            self.reap(lane)
            if dispatcher.poll() is None: dispatcher.kill()
            dispatcher.communicate()
            if lane is not None: self.all_ended(self.runner())

    def test_the_next_dispatch_stops_a_dead_dispatchers_run_and_frees_its_slot_and_admission(self):
        with self.resident() as (lane, _):
            self.assertEqual(len(self.records()), 1)
            os.kill(lane, 0)
            status, output, error = self.qk("remote", "run", "check")
            self.assertEqual(status, 0, output + error)
            self.assertIn("has died; told fake to stop its run", error)
            self.assert_stopped_and_slot_free(lane)
            self.assertEqual(self.records(), [])

    def test_a_worker_start_stops_a_dead_dispatchers_run_and_frees_its_slot_and_admission(self):
        with self.resident() as (lane, _):
            with patch.object(merge_queue, "Worker"), contextlib.redirect_stderr(StringIO()) as error, \
                    contextlib.redirect_stdout(StringIO()):
                merge_queue.run(self.project)
            self.assertIn("has died; told fake to stop its run", error.getvalue())
            self.assert_stopped_and_slot_free(lane)
            self.assertEqual(self.records(), [])

    def test_a_stopped_queue_gate_stops_its_dead_dispatchers_run_without_a_later_dispatch(self):
        for error in (processes.Canceled("discarded probe"), processes.TimedOut("gate limit")):
            (self.checkout(0) / ".build/resident.pid").unlink(missing_ok=True)
            with self.subTest(error=type(error).__name__), self.resident() as (lane, _):
                worker = merge_queue.Worker(merge_queue.Queue(self.project))
                worker.checkout = self.project
                removal = merge_queue.Removal(worker.queue, [])
                with contextlib.redirect_stderr(StringIO()) as said:
                    worker.lane_stopped("resident", time.time(), error, removal)
                self.assertIn("has died; told fake to stop its run", said.getvalue())
                self.assert_stopped_and_slot_free(lane)
                self.assertEqual(self.records(), [])

    def test_a_stopped_queue_gate_leaves_a_live_dispatchers_run_alone(self):
        with self.resident(kill=False) as (lane, dispatcher):
            worker = merge_queue.Worker(merge_queue.Queue(self.project))
            worker.checkout = self.project
            removal = merge_queue.Removal(worker.queue, [])
            with contextlib.redirect_stderr(StringIO()) as said:
                worker.lane_stopped("resident", time.time(), processes.Canceled("another gate"), removal)
            self.assertEqual(said.getvalue(), "")
            os.kill(lane, 0)
            self.assertIsNone(dispatcher.poll())
            self.assertEqual(len(self.records()), 1)

    def test_a_live_dispatchers_run_is_left_alone_by_the_next_dispatch(self):
        # The negative control: a Mac that sleeps leaves its dispatcher alive, as this one is.
        with self.resident(kill=False) as (lane, dispatcher):
            error = StringIO()
            with contextlib.redirect_stderr(error): remote.stop_dead_dispatches()
            self.assertEqual(error.getvalue(), "")
            self.assertEqual(len(self.records()), 1)
            time.sleep(stretched(1.5))
            os.kill(lane, 0)
            self.assertIsNone(dispatcher.poll())

    def test_an_unreadable_dispatcher_leaves_its_run_and_recovery_record_alone(self):
        path = remote.dispatch_records() / "dispatch.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"journal": "dispatch", "host": "fake", "pid": 1234, "start": "Mon Jan  1 00:00:00 2001"}
        path.write_text(json.dumps(record))
        unreadable = subprocess.CompletedProcess([], 1, "", "permission denied")
        with patch.object(resources.os, "kill"), patch.object(resources.subprocess, "run", return_value=unreadable), \
                patch.object(resources, "kernel_start", side_effect=PermissionError("process start is unreadable")), \
                patch.object(remote, "ssh") as connect, contextlib.redirect_stderr(StringIO()) as error:
            remote.stop_dead_dispatches()
        connect.assert_not_called()
        self.assertEqual(error.getvalue(), "")
        self.assertEqual(json.loads(path.read_text()), record)

    def test_a_record_whose_pid_another_process_now_has_is_told_from_its_dispatcher_by_start_time(self):
        # A kill -0 would read the dispatcher as alive for as long as the other process lasts, as after a reboot.
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        with self.resident() as (lane, _):
            path = self.records()[0]
            record = json.loads(path.read_text())
            # Its dispatcher started years before the process that has this PID now did.
            path.write_text(json.dumps({**record, "pid": other.pid, "start": "Mon Jan  1 00:00:00 2001"}))
            error = StringIO()
            with contextlib.redirect_stderr(error): remote.stop_dead_dispatches()
            self.assertIn("has died; told fake to stop its run", error.getvalue())
            self.assert_stopped_and_slot_free(lane)
            self.assertEqual(self.records(), [])
            # The process that has the PID now is nobody's dispatcher, and nothing was sent to it.
            self.assertIsNone(other.poll())

    def test_a_farm_mac_out_of_reach_leaves_the_record_and_reports_nothing_stopped(self):
        with self.resident() as (lane, _):
            error = StringIO()
            with patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}), contextlib.redirect_stderr(error):
                remote.stop_dead_dispatches()
            self.assertIn("could not be told to stop its run", error.getvalue())
            # Said as housekeeping for an earlier dispatch, and not again the same day (vocaro/queuekeeper#402).
            self.assertIn("housekeeping for an earlier dispatch, not this run", error.getvalue())
            self.assertNotIn("told fake to stop", error.getvalue())
            self.assertEqual(len(self.records()), 1)
            again = StringIO()
            with patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}), contextlib.redirect_stderr(again):
                remote.stop_dead_dispatches()
            self.assertEqual(again.getvalue(), "")
            self.assertEqual(len(self.records()), 1)
            os.kill(lane, 0)
            # Once it can be reached, the record that stayed does its work.
            with contextlib.redirect_stderr(StringIO()): remote.stop_dead_dispatches()
            self.assert_stopped_and_slot_free(lane)
            self.assertEqual(self.records(), [])

    def silent_connection(self, marker, **more):
        """Have a dispatch's connection go silent once marker exists (SILENT)."""
        (self.tools / "silent.py").write_text(SILENT)
        return self.dropping(marker, FAKE_DROPPER=str(self.tools / "silent.py"), **more)

    def test_a_leased_run_stops_on_silence_and_reports_unmeasured(self):
        self.hold()
        # The leased run must stop after this fixed silence. Its stand-in can outlast it under load.
        marker, silence = self.checkout(0) / ".build/leased.pid", 6
        command = ("import os, pathlib, time; pathlib.Path('.build').mkdir(exist_ok=True); "
                   "part = pathlib.Path('.build/leased.part'); part.write_text(str(os.getpid())); "
                   "part.rename('.build/leased.pid'); time.sleep(" + str(stretched(30)) + ")")
        lane = None
        try:
            with self.silent_connection(marker), patch.object(remote, "HEARTBEAT_SECONDS", 0.2), \
                    patch.object(remote, "HEARTBEAT_SILENCE", silence):
                status, output, error = self.qk("remote", "admit", "--device", "iPhone", "--device-owner", "session-a",
                                                 "--", sys.executable, "-c", command)
            lane = int(marker.read_text())
            self.assertEqual(status, lane_results.UNMEASURED, output + error)
            self.assertIn(f"nothing from the dispatcher for {silence}s", error)
            self.assertIn("No result from fake", error)
            self.assertFalse((self.project / ".build/queuekeeper/remote/admit/source.json").exists())
            self.all_ended(lane, self.runner())
        finally:
            self.reap(lane)

    def test_a_run_before_attached_stops_on_silence(self):
        # `attached` never arrives; the watcher still stops once the fixed silence limit elapses.
        marker, silence = Path(self.temp.name) / "silent-from-the-start", 6
        marker.touch()
        pid = self.checkout(0) / ".build/slow.pid"
        with self.silent_connection(marker), patch.object(remote, "HEARTBEAT_SECONDS", 0.2), \
                patch.object(remote, "HEARTBEAT_SILENCE", silence):
            status, output, error = self.qk("remote", "run", "slow")
        self.assertEqual(status, lane_results.UNMEASURED, output + error)
        self.assertIn(f"nothing from the dispatcher for {silence}s", error)
        self.assertFalse((self.project / ".build/queuekeeper/remote/slow/source.json").exists())
        with patch.object(remote, "configured", return_value="another-mac"):
            self.assertEqual(remote.dispatched(self.project, "slow", 0), "fake")
        if pid.exists(): self.all_ended(int(pid.read_text()))

    def test_a_journaled_run_after_attached_survives_silence(self):
        # Keep heartbeats until `attached` reaches the host's input. After that the lane outlasts two fixed
        # silence windows. Only the guard for a missing acknowledgement or a hung command stretches with load.
        silence = 4
        marker = Path(self.temp.name) / "outlasting-attached"
        command = ("import pathlib, time\n"
                   f"attached = pathlib.Path({str(marker)!r})\n"
                   f"deadline = time.monotonic() + {stretched(30)}\n"
                   "while not attached.exists():\n"
                   "    if time.monotonic() >= deadline: raise SystemExit('attachment did not arrive')\n"
                   "    time.sleep(0.05)\n"
                   f"time.sleep({2 * silence})\n"
                   "print('Ran 1 tests')")
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"]["outlasting"] = {"command": [sys.executable, "-c", command], "resource": "heavy",
                                           "timeout": int(stretched(45)) + 2 * silence, "minimumTests": 1}
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)
        with self.silent_connection(marker, FAKE_SILENT_AFTER_ATTACHED="1"), patch.object(remote, "HEARTBEAT_SECONDS", 0.2), \
                patch.object(remote, "HEARTBEAT_SILENCE", silence):
            status, output, error = self.qk("remote", "run", "outlasting")
        self.assertEqual(status, 0, output + error)
        self.assertTrue(marker.exists())
        self.assertNotIn("nothing from the dispatcher", output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/outlasting/source.json").read_text())
        self.assertFalse(receipt["result"]["stopped"])

    def test_a_leased_run_with_heartbeats_outlasts_the_silence(self):
        # The negative control for the silence: heartbeats keep a leased run, for the bound and more.
        self.hold()
        silence = stretched(4)
        command = f"import time; time.sleep({silence * 2}); print('finished')"
        with patch.object(remote, "HEARTBEAT_SECONDS", 0.2), patch.object(remote, "HEARTBEAT_SILENCE", silence):
            status, output, error = self.qk("remote", "admit", "--device", "iPhone", "--device-owner", "session-a",
                                             "--", sys.executable, "-c", command)
        self.assertEqual(status, 0, output + error)
        self.assertIn("finished", output)
        self.assertNotIn("nothing from the dispatcher", output + error)

    def test_a_connection_this_mac_slept_through_says_so_rather_than_that_the_farm_mac_is_away(self):
        # As at 22:13 UTC on 2026-10-27: another Mac accepted queuekeeper's first connection, this Mac slept
        # for 210 s with it open, and ssh timed out two minutes after this Mac woke. queuekeeper said to wake
        # another Mac, which was awake.
        said = "Connection to 192.0.2.7 port 22 timed out"
        with patch.dict(os.environ, {"FAKE_SSH_SAYS": said}), \
                patch.object(remote, "asleep", side_effect=[1000.0, 1210.0]):
            status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 2, output + error)
        self.assertIn(f"queuekeeper: fake cannot be reached: {said}; ssh's TCP connection was made, so the address answered, "
                      "and then the SSH exchange timed out; this Mac slept for 210 s while ssh waited, and a Mac "
                      "asleep answers nothing, so the timeout says nothing of fake; to fix it, keep this Mac awake "
                      "while queuekeeper connects to fake; `ssh fake true` shows whether fake answers now", error)
        self.assertNotIn("wake fake", error)
        self.assertFalse(self.checkout(0).exists())
        # Awake, the same timeout says only that another Mac answered and then fell silent.
        with patch.dict(os.environ, {"FAKE_SSH_SAYS": said}), \
                patch.object(remote, "asleep", side_effect=[1000.0, 1001.0]):
            status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 2, output + error)
        self.assertIn("the SSH exchange timed out; to fix it, see whether fake is overloaded or its sshd is stuck",
                      error)
        self.assertNotIn("slept", error)

    def test_a_census_that_fails_is_reported_and_stops_no_run(self):
        with patch.object(remote, "census_command", return_value="sh -c 'echo census broke >&2; exit 3'"):
            status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertIn("remote: could not list the processes left over from runs on fake: exit 0: census broke", error)
        self.assertIn(f"check at {self.commit[:12]}", error)
        # A census that runs and finds nothing says nothing.
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("left over", error)

    def test_a_dispatch_fast_forwards_the_farm_macs_own_toolkit_checkout_and_runs_whatever_became_of_it(self):
        base = Path(self.temp.name) / "kit-origin"
        where = f"fake's toolkit checkout ~/{offload_host.TOOLKIT_CHECKOUT}"
        # None there: said, and the run goes on.
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"remote: left {where} as it is: there is no git checkout at ~/{offload_host.TOOLKIT_CHECKOUT}",
                      error)
        _origin, seed, checkout = toolkit_clone(base, self.home)
        start = git(checkout, "rev-parse", "HEAD")
        tip = land(seed)
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"remote: updated {where} from {start[:12]} to {tip[:12]}, 1 commit of origin/main", error)
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), tip)
        self.assertIn(f"check at {self.commit[:12]}", error)
        # The work ran from the dispatched toolkit checkout, never from this one.
        receipt = json.loads((self.project / ".build/queuekeeper/remote/check/source.json").read_text())
        self.assertEqual(receipt["toolkit"], git(self.toolkit, "rev-parse", "HEAD"))
        # Current: nothing said.
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("toolkit checkout", error)
        # Changes there: left as they are, said, and the run goes on.
        land(seed, "more.txt")
        (checkout / "README.md").write_text("the owner's edit\n")
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"remote: left {where} at {tip[:12]} as it is: it has 1 changed or untracked path: README.md",
                      error)
        self.assertEqual((git(checkout, "rev-parse", "HEAD"), (checkout / "README.md").read_text()),
                         (tip, "the owner's edit\n"))
        self.assertIn(f"check at {self.commit[:12]}", error)

    def test_a_toolkit_update_that_breaks_stops_no_run(self):
        _origin, seed, checkout = toolkit_clone(Path(self.temp.name) / "kit-origin", self.home)
        land(seed)
        start = git(checkout, "rev-parse", "HEAD")
        # Its lock is a directory, which no open can take: the update fails, and says so.
        lock = self.home / remote.ROOT / offload_host.UPDATE_LOCK
        lock.mkdir(parents=True)
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"as it is: its lock in {self.home / remote.ROOT} could not be opened", error)
        self.assertIn(f"check at {self.commit[:12]}", error)
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), start)

    def test_a_reap_before_a_dispatch_is_printed_and_its_problem_stops_no_run(self):
        item = {"name": "Example Duo 1", "udid": "U", "pid": 7, "reason": "it has run 3.0 h"}
        for report, said in [({"stopped": [item], "problem": None}, "remote: on fake, stopped Example Duo 1 (U), PID 7: it has run 3.0 h"),
                             ({"stopped": [], "problem": "the device record could not be read"},
                              "remote: on fake, stopped no further simulator: the device record could not be read")]:
            answer = shlex.quote(json.dumps({"leftovers": [], "reap": report}))
            with self.subTest(said), patch.object(remote, "census_command", return_value=f"echo {answer}") as census:
                status, output, error = self.qk("remote", "run", "check")
            self.assertEqual(status, 0, output + error)
            self.assertIn(said, error)
            self.assertEqual(census.call_args[0][1], {"pools": []})
            self.assertIn(f"check at {self.commit[:12]}", error)

    def test_the_farm_macs_credential_file_is_the_runs_only_git_credential_helper(self):
        log = self.project / ".build/queuekeeper/remote/helpers/run.log"
        self.assertEqual(self.qk("remote", "run", "helpers")[0], 0)
        self.assertNotIn("store", log.read_text())
        credentials = self.home / remote.ROOT / "git-credentials"
        credentials.write_text("https://someone:dummy-not-a-token@example.invalid\n")
        self.assertEqual(self.qk("remote", "run", "helpers")[0], 0)
        text = log.read_text()
        # An empty value resets the helpers that system and global configuration name.
        self.assertIn(f"'', 'store --file={credentials}']", text)
        self.assertIn("['username=someone']", text)

    def test_a_kept_keychain_password_that_cannot_unlock_the_login_keychain_refuses_the_run(self):
        # Without a kept password a run unlocks nothing, as before keep-unlocked.
        status, output, error = self.qk("remote", "admit", "--", sys.executable, "-c", "print('the work ran')")
        self.assertEqual(status, 0, output + error)
        self.assertIn("the work ran", output)
        # The run's keychain line says "unlocked PATH for this run's session"; the policy it prints speaks of
        # unlocked screens, so the check is for that line.
        self.assertNotIn("for this run's session", output + error)
        # A kept password for a login keychain this other Mac does not have: the run does not start. The desktop
        # plugin unlocks before the first lane there, the provision lane, whose output says why and how to fix it.
        kept = self.home / remote.ROOT / offload_host.KEYCHAIN_PASSWORD
        kept.write_text("not a real password\n")
        status, output, error = self.qk("remote", "admit", "--", sys.executable, "-c", "print('the work ran')")
        self.assertEqual(status, 2, output + error)
        login = self.home / offload_host.KEYCHAINS / offload_host.LOGIN_KEYCHAIN
        self.assertIn(f"{kept} holds the password of {login}, which is not there", output + error)
        # The project holds no copy of the launcher, so the fix names the installed qk (vocaro/queuekeeper#339).
        self.assertIn("run `qk keychain keep-unlocked --target ", output + error)
        self.assertNotIn("scripts/qk keychain", output + error)
        self.assertNotIn("the work ran", output)

    def run_here(self, *arguments):
        """qk run, with this Mac's policy refresh, which would fetch GitHub, left out."""
        with patch.object(cli, "refresh_policy", return_value="policy"):
            return self.qk("run", *arguments)

    def scroll_bars_recording(self, name, setting, *devices):
        """A recording of defaults and ioreg (offload_host.SCROLL_BARS_RECORDING) for one Mac, its path."""
        path = self.project.parent / f"scroll-bars-{name}.json"
        listed = [{"Product": device, "PrimaryUsagePage": 1, "PrimaryUsage": 2} for device in devices]
        path.write_text(json.dumps({"defaults": [0, f"{setting}\n", ""],
                                    "ioreg": [0, plistlib.dumps(listed).decode(), ""]}))
        return str(path)

    def test_a_lanes_record_says_which_scroll_bar_kind_the_mac_that_ran_it_gives(self):
        """historical issue 229: a dispatched lane's record and log carry another Mac's reading, with this Mac's
        beside it as the sender's, and a lane run here carries this Mac's, each said once in the log."""
        here, there = self.scroll_bars_recording("here", "Automatic"), self.scroll_bars_recording("there", "Automatic", "USB Mouse")
        with patch.dict(os.environ, {offload_host.SCROLL_BARS_RECORDING: here, "FAKE_SCROLL_BARS": there}):
            status, output, error = self.run_here("check")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/check/source.json").read_text())
        self.assertEqual((receipt["result"]["host"]["scrollBars"]["kind"], receipt["result"]["host"]["scrollBars"]["pointingDevices"]),
                         ("legacy", ["USB Mouse"]))
        self.assertEqual(receipt["local"]["scrollBars"]["kind"], "overlay")
        self.assertEqual(receipt["result"]["receipt"]["scrollBars"]["kind"], "legacy")
        self.assertEqual(receipt["result"]["receipt"]["displays"]["online"][0]["scale"], 1)
        self.assertIn("queuekeeper: displays: Test display (main)", output + error)
        self.assertEqual((output + error).count("queuekeeper: displays: "), 1, output + error)
        # check has a provision lane, which runs first on another Mac and says nothing of its own.
        self.assertRegex(output + error, r"queuekeeper: scroll bars: legacy \(AppleShowScrollBars Automatic, pointing devices: USB Mouse\) "
                                         r"on \S+ at ")
        self.assertEqual((output + error).count("queuekeeper: scroll bars: "), 1, output + error)
        # Run here, the record and the line are this Mac's.
        with patch.dict(os.environ, {offload_host.SCROLL_BARS_RECORDING: here, "FAKE_SCROLL_BARS": there}):
            status, output, error = self.run_here("--here", "gate")
        self.assertEqual(status, 0, output + error)
        receipt = self.ran_here()
        self.assertEqual((receipt["ranOn"], receipt["scrollBars"]["kind"]), ("this Mac", "overlay"))
        self.assertRegex(error, r"queuekeeper: scroll bars: overlay \(AppleShowScrollBars Automatic, no pointing device but a built-in "
                                r"one\) on this Mac \(\S+\) at ")
        self.assertEqual(error.count("queuekeeper: scroll bars: "), 1, error)
        self.assertEqual(receipt["displays"]["online"][0]["scale"], 1)
        self.assertEqual(error.count("queuekeeper: displays: "), 1, error)

    def test_a_reading_that_cannot_be_taken_says_so_in_the_record_and_the_log(self):
        """historical issue 229: the lane still runs, and nothing unread is recorded as a value."""
        missing = str(self.project.parent / "no-scroll-bars-recording.json")
        with patch.dict(os.environ, {offload_host.SCROLL_BARS_RECORDING: missing}):
            status, output, error = self.run_here("--here", "gate")
        self.assertEqual(status, 0, output + error)
        read = self.ran_here()["scrollBars"]
        self.assertEqual((read["kind"], read["setting"], read["pointingDevices"]), ("unknown", None, None))
        self.assertIn("queuekeeper: scroll bars: unknown (AppleShowScrollBars could not be read: the recording", error)

    def test_a_heavy_lane_runs_on_the_farm_mac_first(self):
        status, output, error = self.qk("run", "gate")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"Ran 2 tests in {self.checkout(0).resolve()}",
                      (self.project / ".build/queuekeeper/remote/gate/run.log").read_text())
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        self.assertEqual(self.qk("remote", "passed", "gate")[0], 0)
        # A lane with no buildHost runs without a refusal.
        self.assertNotIn("example-project#58", error)

    def test_every_heavy_lane_goes_to_the_farm_mac_unless_it_says_why_and_each_receipt_says_where_it_ran(self):
        # check is heavy and says nothing of another Mac: it goes there, where its provision lane runs first.
        status, output, error = self.run_here("check")
        self.assertEqual(status, 0, output + error)
        self.assertTrue((self.checkout(0) / ".build/provisioned").exists())
        self.assertFalse((self.project / ".build/queuekeeper/check").exists())
        receipt = json.loads((self.project / ".build/queuekeeper/remote/check/source.json").read_text())
        self.assertEqual((receipt["ranOn"], receipt["mac"], receipt["host"]), ("fake", offload_host.mac_name(), "fake"))
        # Another Mac's own receipt says so too, and names the Mac that sent the run.
        there = receipt["result"]["receipt"]
        self.assertEqual((there["ranOn"], there["dispatchedFrom"]), (offload_host.mac_name(), offload_host.mac_name()))
        self.assertNotIn("hereBecause", there)
        # build says why it stays here, and a group that runs it stays with it; a self lane, whose script admits its
        # own parts, runs where it starts.
        for lane, because in [("build", "the lane says: its goldens come from this Mac's GPU"),
                              ("local-pair", "its lane build says: its goldens come from this Mac's GPU"),
                              ("own", "a self lane runs where it starts, and its script admits each of its parts")]:
            with self.subTest(lane):
                status, output, error = self.run_here(lane)
                self.assertEqual(status, 0, output + error)
                receipt = json.loads((self.project / ".build/queuekeeper" / lane / "source.json").read_text())
                self.assertEqual((receipt["ranOn"], receipt["mac"], receipt["hereBecause"]),
                                 ("this Mac", offload_host.mac_name(), because))
                self.assertFalse((self.project / ".build/queuekeeper/remote" / lane).exists())

    def test_a_direct_provision_run_prepares_the_checkout_that_called_it(self):
        marker = self.project / ".build/provisioned"
        # The fake farm has room, but only an explicit remote run prepares its checkout.
        status, output, error = self.run_here("provision")
        self.assertEqual(status, 0, output + error)
        self.assertTrue(marker.exists())
        receipt = json.loads((self.project / ".build/queuekeeper/provision/source.json").read_text())
        self.assertEqual((receipt["ranOn"], receipt["hereBecause"]),
                         ("this Mac", "the provision lane prepares this checkout"))
        self.assertFalse(self.checkout(0).exists())
        marker.unlink()
        for option in ("--offload-only", "--offload-wait"):
            with self.subTest(option=option):
                status, output, error = self.run_here(option, "provision")
                self.assertEqual(status, 2, output + error)
                self.assertIn(f"{option} cannot offer it to another Mac", error)
        self.assertFalse(marker.exists())
        self.assertFalse(self.checkout(0).exists())

        status, output, error = self.qk("remote", "run", "provision")
        self.assertEqual(status, 0, output + error)
        self.assertTrue((self.checkout(0) / ".build/provisioned").exists())
        self.assertFalse(marker.exists())

    def test_a_lane_run_on_this_mac_runs_after_the_provision_lane_in_its_checkout(self):
        """vocaro/queuekeeper#19: check needs what the provision lane makes, and found it only on another Mac."""
        made = self.project / ".build/provisioned"
        for arguments, because in [(("--here", "check"), "--here"), (("check",), "exclusive work holds fake: ")]:
            with self.subTest(arguments), contextlib.ExitStack() as stack:
                made.unlink(missing_ok=True)
                if arguments == ("check",): stack.enter_context(self.busy_farm_mac())
                status, output, error = self.run_here(*arguments)
                self.assertEqual(status, 0, output + error)
                self.assertTrue(made.exists())
                receipt = json.loads((self.project / ".build/queuekeeper/check/source.json").read_text())
                self.assertEqual(receipt["ranOn"], "this Mac")
                self.assertTrue(receipt["hereBecause"].startswith(because), receipt["hereBecause"])
                # The provision lane ran here as a lane of its own, with its own receipt, and said nothing.
                provision = json.loads((self.project / ".build/queuekeeper/provision/source.json").read_text())
                self.assertEqual((provision["exitStatus"], provision["ranOn"], provision["hereBecause"]),
                                 (0, "this Mac", "the provision lane prepares this checkout"))
                self.assertEqual(error.count("queuekeeper: scroll bars: "), 1, error)
        # The provision lane itself runs once, and a self lane, which takes no admission, is provisioned too.
        made.unlink()
        self.assertEqual(self.run_here("--here", "provision")[0], 0)
        self.assertTrue(made.exists())
        made.unlink()
        self.assertEqual(self.run_here("own")[0], 0)
        self.assertTrue(made.exists())

    def test_the_provision_lane_before_a_lane_here_runs_once_and_leaves_the_wait_record_the_lanes(self):
        """vocaro/queuekeeper#19: a stacked gate reads the record for the Mac whose live process started the lane."""
        from queuekeeper import lane_wait
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        record, ran = self.project / ".build/queuekeeper/.waits/check.json", []
        directory = self.project / ".build/queuekeeper/check"
        def child(command, **options):
            # As the nested `qk run --here provision` leaves the record it shares: started, by a process now gone.
            ran.append(command[-3:])
            lane_wait.write({"kind": None, "reason": None, "mac": lane_wait.HERE, "offer": None, "stranded": False,
                             "pid": 99999999, "admitted": True, "probes": None, "since": None})
            return 0
        with patch.dict(os.environ, {lane_wait.VARIABLE: str(record)}), patch.object(processes, "run", child):
            # The negative controls: the provision lane itself, nested work, a self lane's part and dispatched work.
            self.assertIsNone(cli.provisioned_here(self.project, settings, "provision", {}, False, directory))
            self.assertIsNone(cli.provisioned_here(self.project, settings, "check", {}, True, directory))
            for variable in (cli.SELF_LANE, remote.DISPATCHER):
                with patch.dict(os.environ, {variable: "outer"}):
                    self.assertIsNone(cli.provisioned_here(self.project, settings, "check", {}, False, directory))
            self.assertIsNone(cli.provisioned_here(self.project, {"lanes": {"check": {}}}, "check", {}, False, directory))
            self.assertEqual(ran, [])
            self.assertIsNone(cli.provisioned_here(self.project, settings, "check", {}, False, directory))
            self.assertEqual(ran, [["run", "--here", "provision"]])
            found = lane_wait.read(record)
        self.assertEqual((found["pid"], found["admitted"], found["mac"]), (os.getpid(), True, lane_wait.HERE))

    def test_a_lane_does_not_run_on_this_mac_when_its_provision_lane_fails_there(self):
        """vocaro/queuekeeper#19: the lane's command never starts, and the run ends as a misconfigured Mac's."""
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"]["provision"]["command"] = [sys.executable, "-c", "print('no corpus'); raise SystemExit(4)"]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
        commit_all(self.project)
        status, output, error = self.run_here("--here", "gate")
        # As when another Mac's provision lane fails: this Mac's environment, and no verdict on the commit.
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        log = self.project / ".build/queuekeeper/provision/run.log"
        self.assertIn(f"queuekeeper: gate not run: this Mac ({offload_host.mac_name()}) could not provision its checkout: the "
                      f"provision lane exited 4 in {self.project.resolve()}, so gate did not run here; its log is "
                      f"{log.resolve()}\nqueuekeeper: to fix it, give this Mac what provisioning needs", error)
        self.assertIn("no corpus", log.read_text())
        self.assertFalse((self.project / ".build/queuekeeper/gate/run.log").exists())
        self.assertIn(f"qk run gate: not run (exit {remote.MISCONFIGURED})", error)
        # A provision lane that got no admission or ended unmeasured ran nothing to judge: the lane ends as it did.
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        directory = self.project / ".build/queuekeeper/gate"
        for status in (resources.BUSY, lane_results.UNMEASURED):
            with self.subTest(status=status), patch.object(processes, "run", return_value=status), \
                    contextlib.redirect_stderr(StringIO()) as said:
                self.assertEqual(cli.provisioned_here(self.project, settings, "gate", {}, False, directory), status)
                self.assertIn(f"gate not run on this Mac: its provision lane gave no verdict here (exit {status})",
                              said.getvalue())

    def test_buildhost_on_a_lane_or_group_is_refused_before_anything_runs_on_either_mac(self):
        # historical issue 58 removed it. A checkout that still gives it, true to send a lane there or
        # false to keep it here, is refused, rather than having its work go where it did not say.
        refused = ("queuekeeper: queuekeeper.json gives {} \"buildHost\", which has been removed: every heavy or "
                   "exclusive lane goes to another Mac unless it says why it stays, with \"here\": \"REASON\", so "
                   "delete {}, and rebase a checkout older than that change onto main\n")
        original = (self.project / "queuekeeper.json").read_text()
        for marks, named, pronoun in [({"gate": True}, "gate", "it"), ({"gate": False}, "gate", "it"),
                                      ({"pair": True}, "pair", "it"), ({"pair": False}, "pair", "it"),
                                      ({"gate": True, "pair": False}, "gate and pair", "each"),
                                      ({"fail": True, "gate": False, "pair": True}, "fail, gate and pair", "each")]:
            with self.subTest(marks):
                settings = json.loads(original)
                for name, value in marks.items(): settings["lanes"][name]["buildHost"] = value
                (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
                for arguments in (["gate"], ["--here", "gate"], ["--offload-only", "gate"], ["pair"], ["fail"]):
                    status, output, error = self.run_here(*arguments)
                    self.assertEqual((status, error), (2, refused.format(named, pronoun)), output + error)
                status, output, error = self.qk("remote", "run", "gate")
                self.assertEqual((status, error), (2, refused.format(named, pronoun)), output + error)
                # Nothing ran on any Mac: no result here, and nothing reached another Mac.
                for place in ["gate", "pair", "fail", "remote/gate", "remote/pair"]:
                    self.assertFalse((self.project / ".build/queuekeeper" / place).exists(), place)
                self.assertFalse((self.home / remote.ROOT).exists())
        # The positive control: the same lanes without it run, the heavy one on another Mac.
        (self.project / "queuekeeper.json").write_text(original)
        status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())["ranOn"],
                         "fake")
        self.assertNotIn("buildHost", error)

    def test_a_whole_lane_on_another_mac_is_held_here_to_its_last_pass_on_main(self):
        """The Mac that ran the lane holds none of this repository's kept runs, so the Mac that sent it judges its count
        against them, and keeps and returns a fall as a failure (count_history)."""
        git(self.project, "update-ref", "refs/heads/main", "HEAD")
        status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        kept = remote.store(self.project) / self.commit / "gate.json"
        receipt = json.loads(kept.read_text())
        self.assertEqual(receipt["ranOn"], "fake")
        self.assertEqual(receipt["result"]["receipt"]["tests"], {"executed": 2, "skipped": 0})
        # As if the pass on main had run a test more than the lane now runs.
        receipt["result"]["receipt"]["tests"]["executed"] = 3
        kept.write_text(json.dumps(receipt))
        (self.project / "notes.txt").write_text("a change\n")
        fell = commit_all(self.project)
        status, output, error = self.run_here("gate")
        self.assertEqual(status, 2, output + error)
        self.assertIn(f"gate executed 2 tests, 1 fewer than the 3 its last passing whole run on "
                      f"{receipt['result']['receipt']['mac']} executed at {self.commit[:12]}", error)
        failed = json.loads((remote.store(self.project) / fell / "gate.json").read_text())
        self.assertEqual((failed["result"]["exitStatus"], failed["result"]["receipt"]["outcome"]), (2, "failed"))
        self.assertIn("Tests-Removed: gate", failed["result"]["receipt"]["error"])
        self.assertIsNone(remote.passed(self.project, "gate"))
        # The negative control: a commit that says the lane's tests were removed lands the fall.
        git(self.project, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "--allow-empty",
            "-m", "Remove a test\n\nTests-Removed: gate")
        status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertIn("which a commit since says with Tests-Removed: gate", error)

    def test_a_standalone_lane_inside_a_remote_gate_is_kept_and_held_to_its_count(self):
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"]["ios"] = {"command": [sys.executable, "-c",
            "from pathlib import Path; print(f'Ran {Path(\"selected\").read_text()} tests\\n\\nOK')"]}
        settings["lanes"]["outer"] = {"command": ["sh", "-c",
            '"$0" "$QUEUEKEEPER_ROOT/bin/qk" --project . run --here ios', sys.executable]}
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        (self.project / "selected").write_text("5")
        baseline = commit_all(self.project)
        git(self.project, "update-ref", "refs/heads/main", baseline)

        status, output, error = self.qk("remote", "run", "outer")
        self.assertEqual(status, 0, output + error)
        kept = remote.store(self.project) / baseline / "ios.json"
        receipt = json.loads(kept.read_text())
        self.assertEqual(receipt["outerLane"], "outer")
        self.assertEqual(receipt["result"]["receipt"]["tests"], {"executed": 5, "skipped": 0})

        (self.project / "selected").write_text("4")
        candidate = commit_all(self.project)
        status, output, error = self.qk("remote", "run", "outer")
        self.assertEqual(status, 2, output + error)
        self.assertIn("ios executed 4 tests, 1 fewer than the 5", error)
        self.assertIn("Tests-Removed: ios", error)
        self.assertFalse((remote.store(self.project) / candidate / "ios.json").exists())

        git(self.project, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q",
            "--allow-empty", "-m", "Remove an iOS test\n\nTests-Removed: ios")
        status, output, error = self.qk("remote", "run", "outer")
        self.assertEqual(status, 0, output + error)
        self.assertIn("which a commit since says with Tests-Removed: ios", error)

    def test_dispatched_groups_hold_their_members_to_history_even_inside_a_gate(self):
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        for name in ("ios", "mac"):
            settings["lanes"][name] = {"command": [sys.executable, "-c",
                f"from pathlib import Path; count = int(Path({name!r}).read_text()); "
                + ("print(f\"test_skip_{count} (fixture.Tests.test_skip_{count}) ... skipped 'fixture skip'\"); "
                   if name == "ios" else "") +
                "print(f'Ran {count + 1} tests\\n\\nOK (skipped=1)')"]}
        settings["lanes"]["suites"] = {"parallel": ["ios", "mac"]}
        settings["lanes"]["outer"] = {"command": ["sh", "-c",
            '"$0" "$QUEUEKEEPER_ROOT/bin/qk" --project . run --here suites', sys.executable]}
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        def landed(ios, mac):
            (self.project / "ios").write_text(str(ios))
            (self.project / "mac").write_text(str(mac))
            commit = commit_all(self.project)
            git(self.project, "update-ref", "refs/heads/main", commit)
            return commit
        first = landed(5, 3)
        status, output, error = self.qk("remote", "run", "outer")
        self.assertEqual(status, 0, output + error)
        store = remote.store(self.project) / first
        kept = json.loads((store / "suites.json").read_text())
        self.assertEqual(kept["result"]["receipt"]["lanes"]["ios"]["executedTests"], 5)
        artifact = kept["result"]["receipt"]["skipEvidence"]
        manifest = store / kept["keptResults"] / artifact
        evidence = json.loads(manifest.read_text())
        self.assertEqual(evidence["members"]["ios"], {
            "reported": 1, "coverage": "matches-count", "truncated": False,
            "skips": [{"runner": "unittest", "test": "fixture.Tests.test_skip_5", "reason": "fixture skip"}]})
        self.assertEqual(evidence["members"]["mac"], {
            "reported": 1, "coverage": "aggregate-only", "truncated": False, "skips": []})
        self.assertNotIn("fixture.Tests.test_skip_5", json.dumps(kept))
        remote_log = self.checkout(0) / ".build/queuekeeper/suites/lanes/ios.log"
        self.assertIn("fixture.Tests.test_skip_5", remote_log.read_text())
        landed(4, 4)
        for command in (("suites",), ("--serial", "suites"), ("outer",)):
            with self.subTest(command=command):
                status, output, error = self.qk("remote", "run", *command)
                self.assertEqual(status, 1, output + error)
                self.assertIn("suites: ios executed 4 tests, 1 fewer than the 5", error)
                self.assertIn("Tests-Removed: ios", error)
        member = self.lane_files("suites", "ios")[1]
        self.assertEqual((member["outcome"], member["executedTests"]), ("failed", 4))
        self.assertIn("fixture.Tests.test_skip_4", remote_log.read_text())
        self.assertEqual(json.loads(manifest.read_text()), evidence)

    def test_a_reviewed_correction_changes_only_the_nested_groups_execution_floor(self):
        skips = Path(self.temp.name) / "skips"
        skips.write_text("0")
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"].update({
            "unit": {"command": [sys.executable, "-c",
                      f"from pathlib import Path; print('Executed 5 tests, with', Path({str(skips)!r}).read_text(), "
                      "'tests skipped')"]},
            "suites": {"parallel": ["unit"]},
            "gate": {"command": ["sh", "-c", '"$0" "$QUEUEKEEPER_ROOT/bin/qk" --project . run --here suites',
                                 sys.executable]},
        })
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        first = commit_all(self.project)
        git(self.project, "update-ref", "refs/remotes/origin/main", first)
        status, output, error = self.qk("remote", "run", "gate")
        self.assertEqual(status, 0, output + error)
        store = remote.store(self.project)
        historical = store / first / "suites.json"
        original = historical.read_bytes()
        mac = json.loads(original)["mac"]
        skips.write_text("1")
        status, output, error = self.qk("remote", "run", "unit")
        self.assertEqual(status, 0, output + error)
        git(self.project, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "--allow-empty",
            "-m", "Candidate")
        status, output, error = self.qk("remote", "run", "gate")
        self.assertEqual(status, 1, output + error)
        self.assertIn("unit executed 4 tests, 1 fewer than the 5", error)
        command = ("test-count", "correct", "suites", "unit", "--baseline", first, "--mac", mac,
                   "--reason", "Reviewed whole member control")
        status, output, error = self.qk(*command, "--dry-run")
        self.assertEqual(status, 0, output + error)
        self.assertIn("Would record correction", output)
        self.assertFalse((store / "count-corrections").exists())
        status, output, error = self.qk(*command)
        self.assertEqual(status, 0, output + error)
        status, output, error = self.qk("remote", "run", "gate")
        self.assertEqual(status, 0, output + error)
        skips.write_text("2")
        status, output, error = self.qk("remote", "run", "gate")
        self.assertEqual(status, 1, output + error)
        self.assertIn("unit executed 3 tests, 1 fewer than the 4", error)
        self.assertIn("as corrected in", error)
        self.assertEqual(historical.read_bytes(), original)

    def test_a_receipt_from_before_the_rename_counts_as_one_of_now(self):
        # Receipts written before historical issue 58 say another Mac's run ran on the build host.
        self.assertEqual(self.run_here("gate")[0], 0)
        kept = remote.store(self.project) / self.commit / "gate.json"
        receipt = json.loads(kept.read_text())
        self.assertEqual((receipt["ranOn"], receipt["result"]["receipt"]["ranOn"]), ("fake", offload_host.mac_name()))
        for name in ["build host", "second Mac"]:
            with self.subTest(name):
                receipt["ranOn"] = receipt["result"]["receipt"]["ranOn"] = name
                kept.write_text(json.dumps(receipt))
                self.assertEqual(remote.passed(self.project, "gate")["ranOn"], name)
                status, output, _error = self.qk("remote", "passed", "gate")
                self.assertEqual(status, 0)
                self.assertIn(f"gate passed at {self.commit}", output)
        # The negative control: a receipt of a run that failed counts for nothing.
        receipt["result"]["exitStatus"] = 1
        kept.write_text(json.dumps(receipt))
        self.assertIsNone(remote.passed(self.project, "gate"))

    def test_serial_runs_a_group_here_as_the_serial_reference(self):
        status, output, error = self.run_here("--serial", "pair")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/pair/source.json").read_text())
        self.assertEqual((receipt["ranOn"], receipt["hereBecause"], receipt["jobs"]),
                         ("this Mac", "--serial runs the serial reference here", 1))
        self.assertFalse((self.project / ".build/queuekeeper/remote/pair").exists())
        self.assertFalse((self.home / remote.ROOT).exists())
        # The negative control: without --serial the group goes to another Mac.
        self.assertEqual(self.run_here("pair")[0], 0)
        self.assertTrue((self.project / ".build/queuekeeper/remote/pair/source.json").exists())

    def lane_files(self, group, lane, place=None):
        """A lane's log and receipt among its group's results: here, or in the directory place names."""
        lanes = (place or self.project / ".build/queuekeeper/remote" / group) / "lanes"
        return (lanes / f"{lane}.log").read_text(), json.loads((lanes / f"{lane}.json").read_text())

    def test_what_a_lane_writes_in_its_results_comes_back_from_the_farm_mac(self):
        results = self.project / ".build/queuekeeper/remote/transcripts"
        with patch.object(remote.plugins, "report_results") as reported:
            status, output, error = self.qk("remote", "run", "transcripts")
        self.assertEqual(status, 0, output + error)
        # A plugin reports this dispatch's own results, not the latest, which a run beside it may have replaced
        # (vocaro/queuekeeper#9).
        [(reading,)] = [call.args for call in reported.call_args_list]
        self.assertEqual(reading.parent.parent.parent.resolve(), (results.parent / remote.DISPATCHES).resolve())
        self.assertEqual((reading / "session-1/transcript.txt").read_text(), "VO: Next Page")
        self.assertEqual((results / "results/session-1/transcript.txt").read_text(), "VO: Next Page")
        self.assertEqual(json.loads((results / "source.json").read_text())["returned"],
                         ["results/session-1/transcript.txt"])
        self.assertIn(f"remote: 1 file the run wrote in its results/ came back in {results.resolve()}/results", error)
        # A later run that writes nothing there sends back nothing an earlier run left.
        status, output, error = self.qk("remote", "run", "transcripts", "--", "skip")
        self.assertEqual(status, 0, output + error)
        self.assertFalse((results / "results").exists())
        self.assertNotIn("returned", json.loads((results / "source.json").read_text()))
        # Only a file under a returned directory, by a path that stays in it, or one named exactly.
        for path, wanted in [("results/a.txt", True), ("results/x/b.txt", True), ("lanes/x.log", True),
                             ("results/", False), ("results/../run.log", False), ("/results/a", False),
                             ("other/a.txt", False), ("lanes/y.log", False), (None, False)]:
            with self.subTest(path):
                self.assertEqual(remote.returned_path(path, ["lanes/x.log", "results/"]), wanted)

    def test_eng_run_gives_a_lane_its_results_directory_here_and_a_groups_lanes_each_one_of_their_own(self):
        engineering = (self.project / ".build/queuekeeper").resolve()
        status, output, error = self.run_here("--here", "noted")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"results in {engineering}/noted/results\n", (engineering / "noted/run.log").read_text())
        self.assertEqual((engineering / "noted/results/note.txt").read_text(), "noted")
        status, output, error = self.run_here("--serial", "notes")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"results in {engineering}/notes/results/noted\n",
                      (engineering / "notes/lanes/noted.log").read_text())
        self.assertEqual((engineering / "notes/results/noted/note.txt").read_text(), "noted")
        # Each lane's own: one that writes nothing has an empty one.
        self.assertEqual(list((engineering / "notes/results/left").iterdir()), [])

    def test_a_group_on_the_farm_mac_brings_back_what_its_lanes_wrote_in_their_results(self):
        # Wait for an actual observation, rather than assuming a very short command was sampled.
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        observe = ("import os, pathlib, time\n"
                   "path = pathlib.Path(os.environ['QUEUEKEEPER_RESULTS_DIR']).parents[1] / 'lanes/left.progress.json'\n"
                   f"deadline = time.monotonic() + {stretched(30)!r}\n"
                   "while not path.exists():\n"
                   "    if time.monotonic() > deadline: raise SystemExit('no progress observation')\n"
                   "    time.sleep(.01)\nprint('Ran 2 tests')\n")
        settings["lanes"]["left"]["command"] = [sys.executable, "-c", observe]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)
        results = self.project / ".build/queuekeeper/remote/notes"
        status, output, error = self.qk("run", "notes")
        self.assertEqual(status, 0, output + error)
        self.assertEqual((results / "results/noted/note.txt").read_text(), "noted")
        self.assertIn("results/noted/note.txt", json.loads((results / "source.json").read_text())["returned"])
        self.assertIn(f"in {results.resolve()}/results, from noted", error)
        observation = json.loads((results / "source.json").read_text())["result"]["receipt"]["lanes"]["left"]["stall"]
        self.assertEqual((observation["state"], observation["action"]), ("exit-0", "report"))
        there = (self.checkout(0) / ".build/queuekeeper").resolve()
        self.assertIn(f"results in {there}/notes/results/noted\n", self.lane_files("notes", "noted")[0])
        # A lane alone there writes in its own results/, which comes back as the lane's.
        status, output, error = self.qk("run", "kept-tests")
        self.assertEqual(status, 0, output + error)
        self.assertEqual((output + error).count("iPhone: passed 0.500s T/a()\n"), 1, output + error)
        self.assertEqual((output + error).count("iPhone: T/a(): Files Recents loaded after 0 s\n"), 1, output + error)
        record = self.project / ".build/queuekeeper/remote/kept-tests/results/simulator-tests/iPhone.json"
        self.assertEqual(json.loads(record.read_text())["tests"][0]["activities"],
                         [{"title": "Files Recents loaded after 0 s", "seconds": 0}])
        status, output, error = self.qk("run", "noted")
        self.assertEqual(status, 0, output + error)
        self.assertEqual((self.project / ".build/queuekeeper/remote/noted/results/note.txt").read_text(), "noted")
        self.assertNotIn(", from ", error)

    def test_an_android_lane_reports_its_returned_emulator_test_results(self):
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["plugins"].append("queuekeeper_android")
        record = {"run": "pixel_8", "keptBy": "qk emulator-tests", "status": 0, "seconds": 3,
                  "crashed": None, "tests": [
                      {"test": "example.Tests#open", "outcome": "failed", "seconds": 0.5, "reason": "AssertionError"},
                      {"test": "example.Tests#close", "outcome": "skipped", "seconds": None}]}
        command = ("import os, pathlib; folder = pathlib.Path(os.environ['QUEUEKEEPER_RESULTS_DIR']) / 'emulator-tests'; "
                   "folder.mkdir(); "
                   f"(folder / 'pixel_8.json').write_text({json.dumps(record)!r}); "
                   "print('FAIL pixel_8: Executed 2 tests, with 1 tests skipped'); "
                   "print('    FAILED example.Tests#open'); raise SystemExit(1)")
        settings["lanes"]["instrumented"] = {"command": [sys.executable, "-c", command], "resource": "heavy"}
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)

        status, output, error = self.qk("run", "instrumented")
        self.assertEqual(status, 1, output + error)
        self.assertEqual(output.count("pixel_8: failed 0.500s example.Tests#open (AssertionError)"), 1, output + error)
        self.assertEqual(output.count("pixel_8: skipped no time example.Tests#close"), 1, output + error)
        self.assertEqual(output.count("pixel_8: 0 passed, 1 failed, 1 skipped, 0 unmeasured (adb exit status 0)"),
                         1, output + error)
        results = self.project / ".build/queuekeeper/remote/instrumented"
        self.assertEqual(json.loads((results / "results/emulator-tests/pixel_8.json").read_text()), record)
        receipt = json.loads((results / "source.json").read_text())
        self.assertEqual(receipt["returned"], ["results/emulator-tests/pixel_8.json"])
        self.assertEqual(receipt["result"]["exitStatus"], 1)

    def test_a_lane_nested_in_a_dispatched_lane_brings_its_results_back_and_they_are_kept_by_commit(self):
        # The gate at a commit keeps its suites' per-test results, which the slot's next run would overwrite (#218).
        results = self.project / ".build/queuekeeper/remote/nesting"
        status, output, error = self.qk("run", "nesting")
        self.assertEqual(status, 0, (results / "run.log").read_text(errors="replace") if (results / "run.log").exists()
                         else output + error)
        self.assertEqual((results / "results/noted/note.txt").read_text(), "noted")
        kept = remote.store(self.project) / self.commit
        receipt = json.loads((kept / "nesting.json").read_text())
        self.assertEqual(receipt["keptResults"], "nesting.results")
        self.assertEqual((kept / "nesting.results/noted/note.txt").read_text(), "noted")
        status, output, _ = self.qk("remote", "passed", "nesting")
        self.assertEqual(status, 0, output)
        self.assertIn(f"Its results are kept in {kept / 'nesting.results'}", output)
        # The nested lane's own results stay where they were, in the slot's checkout.
        self.assertEqual((self.checkout(0) / ".build/queuekeeper/noted/results/note.txt").read_text(), "noted")
        # The negative control: a lane that writes nothing in results/ keeps none of its own.
        status, output, error = self.qk("run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("keptResults", json.loads((kept / "check.json").read_text()))
        self.assertFalse((kept / "check.results").exists())

    def test_a_run_sent_to_the_farm_mac_ends_with_one_summary_from_what_came_back(self):
        status, output, error = self.qk("run", "check")
        self.assertEqual(status, 0, output + error)
        lines = error.splitlines()
        receipt = json.loads(Path(lines[-1].removeprefix("  receipt: ")).read_text())
        self.assertEqual(lines[-5:-3], ["qk run check: passed, on fake", "  tests: 2 passed, 0 failed, 0 skipped, 0 unmeasured"])
        self.assertEqual(receipt["lane"], "check")
        # The load of the Mac that ran it, which its own run read and kept in the receipt that came back, beside the
        # verdict (vocaro/queuekeeper#133).
        there = receipt["result"]["receipt"]
        self.assertEqual(there["ranOn"], offload_host.mac_name())
        self.assertGreaterEqual(len(there["load"]["readings"]), 1)
        self.assertEqual(lines[-2], f"  Queuekeeper: {there['toolkit']['revision']}")
        self.assertEqual(lines[-3], lane_report.load_line(there, "passed"))
        self.assertRegex(lines[-3], r"^  load: the one-minute load (was highest [\d.]+, last [\d.]+ over \d+ readings?"
                                    r"|could not be read), and the CPU ")
        # Another Mac's own run prints none, which would repeat it with that Mac's paths.
        self.assertEqual((output + error).count("qk run check:"), 1, output + error)
        # A lane that returned the unmeasured status there is not passed here, and says that Mac's load as well.
        status, output, error = self.qk("run", "fail")
        self.assertEqual(status, 3, output + error)
        lines = error.splitlines()
        self.assertEqual(lines[-5], "qk run fail: unmeasured (exit 3), on fake")
        there = json.loads(Path(lines[-1].removeprefix("  receipt: ")).read_text())["result"]["receipt"]
        self.assertEqual(lines[-2], f"  Queuekeeper: {there['toolkit']['revision']}")
        self.assertEqual(lines[-3], lane_report.load_line(there, "unmeasured"))
        self.assertIn("load", there)

    def test_a_lane_group_sent_with_remote_run_ends_with_the_load_of_the_mac_it_ran_on_passed_or_not(self):
        # On 2026-11-13 a gate measured with `qk remote run gate` passed, and nothing it printed or kept gave the
        # load of the Mac it ran on (vocaro/queuekeeper#133).
        status, output, error = self.qk("remote", "run", "pair")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/pair/source.json").read_text())
        there = receipt["result"]["receipt"]
        self.assertEqual(there["parallel"], ["left", "right"])
        self.assertGreaterEqual(len(there["load"]["readings"]), 1)
        said = [line for line in error.splitlines() if line.startswith("remote: load on ")]
        self.assertEqual(said, [f"remote: load on {remote.called('fake')} while pair ran: "
                                f"{lane_report.load_said(there, True)}"], error)
        self.assertRegex(said[0], r"while pair ran: the one-minute load (was highest [\d.]+, last [\d.]+ over \d+ "
                                  r"readings?|could not be read), and the CPU ")
        # A lane that did not pass says it too.
        status, output, error = self.qk("remote", "run", "fail")
        self.assertEqual(status, 3, output + error)
        there = json.loads((self.project / ".build/queuekeeper/remote/fail/source.json").read_text())["result"]["receipt"]
        self.assertIn(f"remote: load on {remote.called('fake')} while fail ran: {lane_report.load_said(there, False)}",
                      error.splitlines())
        # The negative control: `qk run` sent there says it once, in its own summary, and not on a line of its own.
        status, output, error = self.qk("run", "pair")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("remote: load on ", error)
        self.assertEqual(sum(line.startswith("  load: ") for line in error.splitlines()), 1, error)

    def test_keep_keeps_a_runs_results_beside_its_receipt_and_an_earlier_runs_as_an_attempt(self):
        base = Path(self.temp.name) / "keeping"
        kept, results = base / "store/COMMIT", base / "results"
        (results / "suites/ios-tests").mkdir(parents=True)
        (results / "suites/ios-tests/shard.log").write_text("✔ Test \"t\" passed after 0.7 seconds.\n")
        remote.keep(kept, "gate", {"lane": "gate", "run": 1}, results)
        self.assertEqual(json.loads((kept / "gate.json").read_text())["keptResults"], "gate.results")
        self.assertIn("passed after 0.7", (kept / "gate.results/suites/ios-tests/shard.log").read_text())
        self.assertFalse((kept / "gate.attempts").exists())
        # A later run's results replace them beside the receipt, and the earlier run's, with its receipt, become
        # attempt 1 rather than going (#2).
        shutil.rmtree(results)
        (results / "other").mkdir(parents=True)
        (results / "other/note.txt").write_text("later")
        remote.keep(kept, "gate", {"lane": "gate", "run": 2}, results)
        self.assertEqual(sorted(str(p.relative_to(kept)) for p in kept.rglob("*") if p.is_file()),
                         ["gate.attempts/1/receipt.json", "gate.attempts/1/results/suites/ios-tests/shard.log",
                          "gate.json", "gate.results/other/note.txt"])
        self.assertEqual(json.loads((kept / "gate.attempts/1/receipt.json").read_text())["run"], 1)
        self.assertEqual(json.loads((kept / "gate.json").read_text())["run"], 2)
        self.assertEqual([(number, path.relative_to(kept)) for number, path in remote.kept_runs(kept / "gate.results")],
                         [(1, Path("gate.attempts/1/results")), (2, Path("gate.results"))])
        # A run with no results/, or an empty one, keeps none of its own, and the earlier run's stay as an attempt.
        for missing in (None, base / "absent", base / "empty"):
            with self.subTest(missing=missing):
                if missing is not None and missing.name == "empty": missing.mkdir(exist_ok=True)
                # Keeping results moves any still beside the receipt into an attempt too.
                before = len(remote.attempts(kept / "gate.attempts")) + (kept / "gate.results").is_dir()
                remote.keep(kept, "gate", {"lane": "gate"}, results)
                remote.keep(kept, "gate", {"lane": "gate"}, missing)
                self.assertNotIn("keptResults", json.loads((kept / "gate.json").read_text()))
                self.assertFalse((kept / "gate.results").exists())
                self.assertEqual(len(remote.attempts(kept / "gate.attempts")), before + 1)
                self.assertTrue((remote.attempts(kept / "gate.attempts")[-1][1] / "results/other/note.txt").is_file())
        # More than the limit keeps none, and says where they stay.
        with patch.object(remote, "KEPT_RESULTS_LIMIT", 3), \
                contextlib.redirect_stderr(StringIO()) as said:
            remote.keep(kept, "gate", {"lane": "gate"}, results)
        self.assertFalse((kept / "gate.results").exists())
        self.assertIn(f"stay only in {results}", said.getvalue())
        self.assertEqual(sorted(p.name for p in kept.iterdir()), ["gate.attempts", "gate.json"])
        # A commit whose latest run kept nothing is still listed, by its attempts, so they are read and pruned.
        self.assertEqual(remote.all_kept_results(kept.parent), {"gate": [kept / "gate.attempts"]})
        self.assertEqual([number for number, _ in remote.kept_runs(kept / "gate.attempts")], [1, 2, 3, 4, 5])

    def test_keep_keeps_every_attempt_at_a_commit(self):
        base = Path(self.temp.name) / "attempts"
        kept, results = base / "store/COMMIT", base / "results"
        results.mkdir(parents=True)
        (results / "note.txt").write_text("run")
        for run in range(25): remote.keep(kept, "gate", {"lane": "gate", "run": run}, results)
        # No count of reruns removes an earlier one: whether its results may go is results_past_rule's to say.
        self.assertEqual([json.loads((own / "receipt.json").read_text())["run"]
                          for _, own in remote.attempts(kept / "gate.attempts")], list(range(24)))
        self.assertEqual([number for number, _ in remote.kept_runs(kept / "gate.results")], list(range(1, 26)))

    def test_a_group_on_the_farm_mac_brings_each_lanes_log_and_receipt_back(self):
        results = self.project / ".build/queuekeeper/remote/pair"
        for operation in (["run"], ["remote", "run"]):
            with self.subTest(operation):
                shutil.rmtree(results, ignore_errors=True)
                status, output, error = self.qk(*operation, "pair")
                self.assertEqual(status, 0, output + error)
                # It ran there, and each lane's log and receipt came back beside the group's.
                self.assertFalse((self.project / ".build/queuekeeper/pair").exists())
                log, receipt = self.lane_files("pair", "left")
                self.assertIn("Ran 2 tests", log)
                self.assertEqual({key: receipt[key] for key in ("lane", "status", "outcome", "executedTests",
                                                                "skippedTests", "log")},
                                 {"lane": "left", "status": 0, "outcome": "passed", "executedTests": 2,
                                  "skippedTests": 0, "log": "left.log"})
                # A lane's counts read here, from its log and from its receipt.
                log, receipt = self.lane_files("pair", "right")
                self.assertEqual((lane_results.executed_tests(log), lane_results.skipped_tests(log)), (2, 1))
                self.assertEqual((receipt["executedTests"], receipt["skippedTests"], receipt["outcome"]),
                                 (2, 1, "passed"))
                kept = json.loads((results / "source.json").read_text())
                self.assertEqual(kept["returned"], ["lanes/left.log", "lanes/left.json", "lanes/right.log",
                                                    "lanes/right.json",
                                                    "results/" + kept["result"]["receipt"]["skipEvidence"]])
                self.assertEqual(kept["result"]["receipt"]["lanes"]["right"]["executedTests"], 2)
                self.assertIn(f"remote: the logs and receipts of pair's lanes are in "
                              f"{self.project.resolve()}/.build/queuekeeper/remote/pair/lanes: left, right", error)
        # The negative control: without the copy-back, the lanes' files stay in another Mac's checkout.
        there = self.checkout(0) / ".build/queuekeeper/pair"
        shutil.rmtree(results)
        with patch.object(remote, "group_files", return_value=None):
            status, output, error = self.qk("remote", "run", "pair")
        self.assertEqual(status, 0, output + error)
        self.assertTrue((results / "source.json").exists())
        self.assertFalse((results / "lanes").exists())
        self.assertEqual(self.lane_files("pair", "right", there)[1]["executedTests"], 2)
        # A later run that never reaches its lanes sends back nothing an earlier run left there.
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"]["provision"]["command"] = [sys.executable, "-c", "raise SystemExit(4)"]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
        commit_all(self.project)
        status, output, error = self.qk("remote", "run", "pair")
        self.assertEqual(status, 2, output + error)
        self.assertIn("could not provision its checkout", error)
        self.assertTrue((results / "run.log").exists())
        self.assertFalse((results / "lanes").exists())
        self.assertFalse((there / "lanes/right.log").exists())

    def test_a_stalled_direct_or_group_lane_returns_unmeasured_and_retains_its_observations(self):
        # The real ps sampler has its own independent control. Here deterministic samples isolate
        # remote config forwarding, stopping, admission settlement and copying back typed results.
        sampler = self.toolkit / "src/python/queuekeeper/progress.py"
        with sampler.open("a") as output:
            output.write("\ndef cpu(identities, *, unavailable=None, gone=None):\n"
                         "    return {pid: (start, 0) for pid, start in identities.items()} "
                         "if identities else None\n")
        commit_all(self.toolkit)
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        # Fixed: one second is the test's configured quiet bound, not a production calibration.
        settings["lanes"].update({
            "quiet": {"command": [sys.executable, "-c", "import time; time.sleep(120)"],
                      "timeout": round(stretched(30)), "stall": {
                          "seconds": 1, "action": "stop", "reason": "fixture's deliberately idle command"}},
            "quiet-group": {"parallel": ["quiet", "left"]}})
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)
        for lane, observation in (("quiet", "results/progress.json"),
                                  ("quiet-group", "results/quiet/progress.json")):
            status, output, error = self.qk("remote", "run", lane)
            self.assertEqual(status, lane_results.UNMEASURED, output + error)
            directory = self.project / ".build/queuekeeper/remote" / lane
            retained = json.loads((directory / observation).read_text())
            self.assertEqual((retained["phase"], retained["state"]), ("ended", "Stalled"))
            self.assertIsInstance(retained["wait"], str)
            self.assertIn(f"wait {retained['wait']}", output + error)
            self.assertNotEqual(self.qk("remote", "passed", lane)[0], 0)
            if lane == "quiet-group":
                self.assertEqual(self.lane_files(lane, "quiet")[1]["outcome"], "unmeasured")
                self.assertEqual(self.lane_files(lane, "left")[1]["outcome"], "passed")
        # Admission and checkout leases must both be available for a subsequent ordinary run.
        status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)

    def test_a_failed_lane_and_one_its_timeout_ended_bring_their_logs_and_receipts_back(self):
        results = self.project / ".build/queuekeeper/remote/mixed"
        status, output, error = self.qk("run", "mixed")
        self.assertEqual(status, 1, output + error)
        self.assertEqual(json.loads((results / "source.json").read_text())["result"]["exitStatus"], 1)
        log, receipt = self.lane_files("mixed", "broken")
        self.assertIn("Ran 1 tests", log)
        self.assertEqual((receipt["status"], receipt["outcome"], receipt["executedTests"]), (5, "failed", 1))
        log, receipt = self.lane_files("mixed", "overdue")
        self.assertIn("waiting", log)
        self.assertEqual((receipt["status"], receipt["outcome"], receipt["executedTests"]), (3, "unmeasured", None))
        self.assertIn("timed out after 1s", receipt["error"])
        self.assertEqual(self.lane_files("mixed", "left")[1]["outcome"], "passed")
        # The negative control: without the copy-back, the lanes' files stay in another Mac's checkout.
        shutil.rmtree(results)
        with patch.object(remote, "group_files", return_value=None):
            status, output, error = self.qk("run", "mixed")
        self.assertEqual(status, 1, output + error)
        self.assertTrue((results / "source.json").exists())
        self.assertFalse((results / "lanes").exists())
        there = self.checkout(0) / ".build/queuekeeper/mixed"
        self.assertEqual(self.lane_files("mixed", "broken", there)[1]["outcome"], "failed")

    def stop_group(self):
        """Run `qk run stalled` from a dispatcher of its own, stop it once both of the group's lanes
        run on another Mac, and return its output once it has ended."""
        markers = [self.checkout(0) / f".build/{lane}.pid" for lane in ("napper", "dozer")]
        for marker in markers: marker.unlink(missing_ok=True)
        command = [sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project), "run", "stalled"]
        dispatcher = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, preexec_fn=host_isolation.default_signals)
        try:
            # A bound for a busy host, not a measure: the markers end the wait.
            deadline = time.monotonic() + stretched(300)
            while not all(marker.exists() for marker in markers) and dispatcher.poll() is None \
                    and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertTrue(all(marker.exists() for marker in markers),
                            dispatcher.stdout.read().decode() if dispatcher.poll() is not None else "")
            lanes = [int(marker.read_text()) for marker in markers]
            dispatcher.send_signal(signal.SIGTERM)
            output = dispatcher.communicate(timeout=stretched(300))[0].decode()
        finally:
            if dispatcher.poll() is None:
                dispatcher.kill()
                dispatcher.communicate()
        self.assertEqual(dispatcher.returncode, -signal.SIGTERM, output)
        self.assertIn("asking fake to stop the run", output)
        for lane in lanes:
            with self.assertRaises(ProcessLookupError):
                os.kill(lane, 0)
        return output

    def test_a_stopped_group_brings_its_lanes_logs_and_receipts_back(self):
        results = self.project / ".build/queuekeeper/remote/stalled"
        output = self.stop_group()
        self.assertIn("the logs and receipts of stalled's lanes are in", output)
        for lane in ("napper", "dozer"):
            log, receipt = self.lane_files("stalled", lane)
            self.assertIn(f"{lane} started", log)
            self.assertEqual((receipt["status"], receipt["outcome"]), (None, "stopped"))
            self.assertIn("Stopped by SIGTERM", receipt["error"])
        kept = json.loads((results / "source.json").read_text())
        self.assertTrue(kept["result"]["stopped"])
        self.assertEqual(len(kept["returned"]), 4)
        # The negative control: a toolkit without the copy-back leaves the lanes' files in the second
        # Mac's checkout. The dispatcher runs the toolkit's commit, so the change is committed.
        source = self.toolkit / "src/python/queuekeeper/remote.py"
        text = source.read_text()
        source.write_text(text.replace("def group_files(config, lane):\n",
                                       "def group_files(config, lane):\n    return None\n", 1))
        self.assertNotEqual(source.read_text(), text)
        # The dispatcher wrote bytecode, which stays out of the toolkit's commit. Apple's system
        # Python uses a central cache by default; Homebrew writes an adjacent __pycache__ (#368).
        self.assertTrue(Path(importlib.util.cache_from_source(str(source.resolve()))).is_file())
        commit_all(self.toolkit)
        self.assertNotIn("__pycache__", git(self.toolkit, "ls-files"))
        shutil.rmtree(results)
        self.stop_group()
        self.assertTrue(json.loads((results / "source.json").read_text())["result"]["stopped"])
        self.assertFalse((results / "lanes").exists())
        there = self.checkout(0) / ".build/queuekeeper/stalled"
        self.assertEqual(self.lane_files("stalled", "napper", there)[1]["outcome"], "stopped")

    def test_serial_runs_a_groups_lanes_in_turn_on_the_farm_mac_and_counts_for_no_commit(self):
        # Only a group runs in turn: anything else is refused before anything is sent.
        status, output, error = self.qk("remote", "run", "--serial", "check")
        self.assertEqual(status, 2, output + error)
        self.assertIn("--serial runs a lane group, and check is not one", error)
        self.assertTrue(self.nothing_sent())
        results = self.project / ".build/queuekeeper/remote/turns"
        status, output, error = self.qk("remote", "run", "--serial", "turns")
        self.assertEqual(status, 0, output + error)
        kept = json.loads((results / "source.json").read_text())
        self.assertEqual((kept["work"], kept["serial"]), (["run", "--here", "--serial", "turns"], True))
        # Another Mac ran the lanes one at a time, under its own admission, and each came back.
        self.assertEqual(kept["result"]["receipt"]["jobs"], 1)
        self.assertIn("heavy: slot", error)
        self.assertIn(f"{self.checkout(0)} at {self.commit[:12]}", error)
        self.assertIn("first running: False", self.lane_files("turns", "second")[0])
        self.assertEqual([self.lane_files("turns", lane)[1]["outcome"] for lane in ("first", "second")],
                         ["passed", "passed"])
        # The serial reference is no pass of the group's.
        self.assertEqual(self.qk("remote", "passed", "turns")[0], 1)
        # The negative control: without --serial, another Mac runs them side by side, and their pass counts.
        status, output, error = self.qk("remote", "run", "turns")
        self.assertEqual(status, 0, output + error)
        kept = json.loads((results / "source.json").read_text())
        self.assertEqual((kept["work"], kept["result"]["receipt"]["jobs"]), (["run", "--here", "turns"], 2))
        self.assertNotIn("serial", kept)
        self.assertEqual(self.qk("remote", "passed", "turns")[0], 0)

    @contextlib.contextmanager
    def busy_mac(self, slots="FAKE_SLOTS", gate="FAKE_GATE", kind="--exclusive"):
        """Work admitted in a Mac's queue while the block runs: another Mac's, or with HEAVY_SLOT_DIR and
        QUEUEKEEPER_GATE_LOCK_FILE this Mac's. Exclusive work, which holds every slot, unless kind is --whole-host, which
        holds every guaranteed slot, or None, one heavy slot. The holder ends only when the block releases it,
        never because staging a snapshot on a busy host took longer than a sleep (#149)."""
        holder = subprocess.Popen([sys.executable, "-m", "queuekeeper.resources", *([kind] if kind else []),
                                   "--", sys.executable, "-c", "import signal; print('held', flush=True); signal.pause()"],
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, preexec_fn=host_isolation.default_signals, env={
                                      **os.environ, "PYTHONPATH": host_isolation.pythonpath(),
                                      "HEAVY_SLOT_DIR": os.environ[slots], "QUEUEKEEPER_GATE_LOCK_FILE": os.environ[gate]})
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            yield
        finally:
            holder.send_signal(signal.SIGTERM)
            holder.wait(timeout=stretched(60))
            holder.stdout.close()

    @contextlib.contextmanager
    def dispatched_admit(self, *command, leased=False):
        """`qk remote admit -- COMMAND` from a dispatcher process of its own, in this test's session, with the project's
        provision lane left out so that only the command asks the other Mac for admission, and its dispatch id once
        the dispatcher has recorded it. The dispatcher is stopped, and the run it sent, at the block's end."""
        settings = self.project / "queuekeeper.json"
        project = json.loads(settings.read_text())
        project["lanes"].pop("provision", None)
        settings.write_text(json.dumps(project))
        log = Path(self.temp.name) / "withdraw-dispatch.log"
        with log.open("w") as output:
            dispatcher = subprocess.Popen([sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project),
                                           "remote", "admit", "--timeout", "120",
                                           *(["--device", "iPhone", "--device-owner", "session-a"] if leased else []),
                                           "--", *command],
                                          stdout=output, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + stretched(120)
            while not self.dispatch_records_here() and dispatcher.poll() is None and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertEqual(len(self.dispatch_records_here()), 1, log.read_text())
            yield dispatcher, self.dispatch_records_here()[0].stem, log
        finally:
            if dispatcher.poll() is None: dispatcher.terminate()
            try: dispatcher.wait(timeout=stretched(120))
            except subprocess.TimeoutExpired:
                dispatcher.kill()
                dispatcher.wait()

    def dispatch_records_here(self):
        directory = remote.dispatch_records()
        return sorted(directory.glob("*.json")) if directory.exists() else []

    def waiting_there(self):
        """The requests waiting in the other Mac's queue, which its admission keeps."""
        try: queue = json.loads((Path(os.environ["FAKE_SLOTS"]) / resources.QUEUE).read_text())
        except (OSError, ValueError): return []
        return [waiter for waiter in queue.get("waiters", []) if waiter.get("request")]

    def wait_for(self, condition, what):
        deadline = time.monotonic() + stretched(120)
        while not condition() and time.monotonic() < deadline: time.sleep(0.1)
        self.assertTrue(condition(), what)

    def test_a_dispatch_s_request_waiting_in_another_macs_queue_is_withdrawn_by_its_dispatch_id(self):
        with self.busy_mac(kind="--whole-host"), \
                self.dispatched_admit(sys.executable, "-c", "print('work ran')") as (dispatcher, journal, log):
            self.wait_for(self.waiting_there, "the request never waited there")
            self.assertIn(f"qk admissions withdraw {journal}", log.read_text())
            # Someone else's: refused, and nothing changes there.
            with patch.object(resources, "withdrawal_owner", return_value={"shellSession": 1, "sessionStart": "x"}):
                status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("is not owned by this session", output)
            # Another Mac that cannot be reached: said, and nothing changes here.
            with patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}):
                status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("fake could not be asked", output)
            self.assertIn("Nothing was changed here", output)
            self.assertEqual(len(self.dispatch_records_here()), 1)
            self.assertIsNone(dispatcher.poll())
            self.assertEqual(len(self.waiting_there()), 1)
            status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 0, output + error)
            self.assertIn("Withdrawn: fake ended the request", output)
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
            self.assertNotIn("work ran", log.read_text())
            self.wait_for(lambda: not self.waiting_there(), "the request still waits there")

    def test_a_leased_dispatch_can_be_withdrawn_and_its_receipt_recovered_without_a_journal(self):
        self.hold()
        with self.busy_mac(kind="--whole-host"), \
                self.dispatched_admit(sys.executable, "-c", "print('work ran')", leased=True) as (dispatcher, journal, log):
            self.wait_for(self.waiting_there, "the leased request never waited there")
            control = self.home / remote.ROOT / offload_host.DISPATCH_CONTROLS / journal
            self.assertTrue(control.is_dir())
            self.assertEqual((control / offload_host.FRAMES).stat().st_size, 0)
            self.assertEqual(self.journals(), [])
            self.assertIn(f"qk admissions withdraw {journal}", log.read_text())
            with patch.object(resources, "withdrawal_owner", return_value={"shellSession": 1, "sessionStart": "x"}):
                status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("not owned by this session", output)
            connect = remote.ssh
            def lose_reply(*args, **kwargs):
                result = connect(*args, **kwargs)
                self.assertEqual(remote.final_object(result)["withdraw"], "withdrawn")
                return subprocess.CompletedProcess(result.args, 255, "", "connection lost after withdrawal")
            with patch.object(remote, "ssh", side_effect=lose_reply):
                status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
            self.assertNotIn("work ran", log.read_text())
            self.assertFalse(control.exists())
            self.assertEqual(self.journals(), [])
            self.assertEqual(self.dispatch_records_here(), [])
            status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 0, output + error)
            self.assertIn("Withdrawn: fake ended the request", output)
            entry = devices.Record(self.record_here).entry("iPhone")
            self.assertEqual((entry["ownerChatID"], entry["state"]), ("session-a", "reserved"))
            self.assertFalse(devices.running(entry))
            self.assertEqual(entry["run"]["outcome"], "exit 75 (withdrawn)")

    def test_a_leased_dispatch_already_admitted_is_left_alone(self):
        self.hold()
        marker = Path(self.temp.name) / "admitted-lease.pid"
        command = (f"import os, pathlib, time; pathlib.Path({str(marker)!r}).write_text(str(os.getpid())); "
                   "time.sleep(600)")
        pid = None
        with self.dispatched_admit(sys.executable, "-c", command, leased=True) as (dispatcher, journal, log):
            try:
                self.wait_for(lambda: marker.exists() and marker.read_text().strip().isdigit(), "the command never ran")
                pid = int(marker.read_text())
                status, output, error = self.qk("admissions", "withdraw", journal)
                self.assertEqual(status, 1, output + error)
                self.assertIn(f"{journal} has already been admitted on fake. It was left alone.", output)
                os.kill(pid, 0)
                self.assertIsNone(dispatcher.poll())
            finally:
                self.reap(pid)

    def test_a_leased_dispatch_requires_durable_withdrawal_support_from_its_toolkit(self):
        self.hold()
        source = self.toolkit / "src/python/queuekeeper/resources.py"
        text = source.read_text()
        old = text.replace('    parser.add_argument("--offer-withdrawal", action="store_true", help=argparse.SUPPRESS)\n', '')
        self.assertNotEqual(old, text)
        source.write_text(old)
        commit_all(self.toolkit)
        with self.busy_mac(kind="--whole-host"), \
                self.dispatched_admit(sys.executable, "-c", "print('work ran')", leased=True) as (dispatcher, journal, log):
            self.wait_for(self.waiting_there, "the leased request never waited there")
            before = self.waiting_there()
            status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("--offer-withdrawal", output)
            self.assertIsNone(dispatcher.poll())
            self.assertEqual([row["request"] for row in self.waiting_there()],
                             [row["request"] for row in before])

    def test_a_withdrawn_leased_dispatch_is_never_rerun_after_a_notification(self):
        self.hold()
        watches = Watches(BANNER)
        with patch.object(remote, "execute", side_effect=resources.Withdrawn("withdrawn")) as send:
            status, _output, error, runs = self.leased(watches)
        self.assertEqual((status, runs), (resources.BUSY, 0), error)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(watches.devices, [PHONE])
        entry = devices.Record(self.record_here).entry("iPhone")
        self.assertEqual(entry["run"]["outcome"], "exit 75 (withdrawn)")
        self.assertFalse(devices.running(entry))

    def test_a_lost_withdrawal_reply_is_recovered_after_the_dispatcher_and_journal_end(self):
        with self.busy_mac(kind="--whole-host"), \
                self.dispatched_admit(sys.executable, "-c", "print('work ran')") as (dispatcher, journal, log):
            self.wait_for(self.waiting_there, "the request never waited there")
            connect = remote.ssh

            def lose_reply(*args, **kwargs):
                result = connect(*args, **kwargs)
                self.assertEqual(remote.final_object(result)["withdraw"], "withdrawn")
                return subprocess.CompletedProcess(result.args, 255, "", "connection lost after withdrawal")

            with patch.object(remote, "ssh", side_effect=lose_reply):
                status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("withdrawal outcome there is unknown", output)
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
            self.assertNotIn("work ran", log.read_text())
            self.assertEqual(self.dispatch_records_here(), [])
            self.assertFalse((self.home / remote.ROOT / offload_host.JOURNALS / journal).exists())
            # Recovery remains restricted to the original sending session, even after its dispatcher is gone.
            with patch.object(resources, "withdrawal_owner", return_value={"shellSession": 1, "sessionStart": "x"}), \
                    patch.object(remote, "ssh", side_effect=AssertionError("asked another Mac")):
                status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("not owned by this session", output)
            for _ in range(2):
                status, output, error = self.qk("admissions", "withdraw", journal)
                self.assertEqual(status, 0, output + error)
                self.assertIn("Withdrawn: fake ended the request", output)
            self.assertFalse(self.waiting_there())

    @contextlib.contextmanager
    def declining_lane(self, *flags, expect_journal=True, receiver_wait=3600):
        """Keep the receive-side if-free admission waiting until this test settles its offer."""
        free_wait(self.toolkit, receiver_wait, self.free_wait)
        commit_all(self.toolkit)
        settings = self.project / "queuekeeper.json"
        project = json.loads(settings.read_text())
        project["lanes"].pop("provision", None)
        project["lanes"]["check"]["command"] = [sys.executable, "-c",
                                                 "print('withdrawal-test-work-ran'); print('Ran 2 tests')"]
        settings.write_text(json.dumps(project))
        log = Path(self.temp.name) / "withdraw-offer.log"
        with log.open("w") as output:
            dispatcher = subprocess.Popen(self.quick_dispatcher("run", *flags, "check"),
                                          stdout=output, stderr=subprocess.STDOUT)
        try:
            if expect_journal: self.until_said(log, "withdraw ", dispatcher)
            self.wait_for(self.waiting_there, "the offer never waited there")
            record, = self.dispatch_records_here()
            yield dispatcher, record.stem, log
        finally:
            if dispatcher.poll() is None: dispatcher.terminate()
            try: dispatcher.wait(timeout=stretched(120))
            except subprocess.TimeoutExpired:
                dispatcher.kill()
                dispatcher.wait()

    def test_a_withdrawn_first_offer_does_not_run_here_or_offer_again(self):
        with self.busy_here(), self.busy_mac(kind="--whole-host"), self.declining_lane() as (dispatcher, journal, log):
            # A confirmed receiving-side withdrawal is terminal even if this command's reply is lost.
            connect = remote.ssh
            def lose_reply(*args, **kwargs):
                result = connect(*args, **kwargs)
                self.assertEqual(remote.final_object(result)["withdraw"], "withdrawn")
                return subprocess.CompletedProcess(result.args, 255, "", "connection lost after withdrawal")
            with patch.object(remote, "ssh", side_effect=lose_reply):
                status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("outcome there is unknown", output)
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
            self.assertIn("no further offer or local admission", log.read_text())
            self.assertNotIn("withdrawal-test-work-ran", log.read_text())
            self.assertFalse(self.waiting_there())
            self.assertFalse((self.project / ".build/queuekeeper/check").exists())
            status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 0, output + error)
            self.assertIn("without making another offer", output)

    def test_a_withdrawn_offer_recovers_its_receipt_when_all_dispatch_frames_are_lost(self):
        marker = Path(self.temp.name) / "drop-offer"
        with self.dropping(marker):
            drop = DROPPER.replace("        sys.stdout.buffer.write(line)\n        sys.stdout.buffer.flush()",
                                   "        pass")
            (self.tools / "drop.py").write_text(drop)
            with self.busy_here(), self.busy_mac(kind="--whole-host"), \
                    self.declining_lane(expect_journal=False) as (dispatcher, journal, log):
                status, output, error = self.qk("admissions", "withdraw", journal)
                self.assertEqual(status, 0, output + error)
                self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
                self.assertIn("no further offer or local admission", log.read_text())
                self.assertNotIn("withdrawal-test-work-ran", log.read_text())
                self.assertFalse(self.waiting_there())

    def test_a_lost_offer_with_an_unresolved_withdrawal_cannot_fall_back(self):
        marker = Path(self.temp.name) / "drop-offer"
        with self.dropping(marker):
            drop = DROPPER.replace("        sys.stdout.buffer.write(line)\n        sys.stdout.buffer.flush()",
                                   "        pass")
            (self.tools / "drop.py").write_text(drop)
            with self.busy_here(), self.busy_mac(kind="--whole-host"), \
                    self.declining_lane(expect_journal=False) as (dispatcher, journal, log):
                # Publish an intent but lose the request itself, so the receiver has no binding receipt.
                with patch.object(remote, "ssh", return_value=subprocess.CompletedProcess([], 255, "", "lost")):
                    status, output, error = self.qk("admissions", "withdraw", journal)
                self.assertEqual(status, 1, output + error)
                marker.touch()
                self.assertEqual(dispatcher.wait(timeout=stretched(120)), lane_results.UNMEASURED, log.read_text())
                self.assertIn("No result from fake", log.read_text())
                self.assertNotIn("trying the command on this Mac", log.read_text())
                self.assertNotIn("withdrawal-test-work-ran", log.read_text())
                self.wait_for(lambda: not self.waiting_there(), "the lost offer still waits")

    def test_a_confirmed_busy_decline_still_permits_fallback_after_an_unanswered_withdrawal(self):
        with self.busy_mac(kind="--whole-host"), contextlib.ExitStack() as local:
            local.enter_context(self.busy_here())
            with self.declining_lane(receiver_wait=10) as (dispatcher, journal, log):
                # The receiver never gets the withdrawal, and ultimately confirms an ordinary busy decline.
                with patch.object(remote, "ssh", return_value=subprocess.CompletedProcess([], 255, "", "lost")):
                    status, output, error = self.qk("admissions", "withdraw", journal)
                self.assertEqual(status, 1, output + error)
                local.close()
                self.assertEqual(dispatcher.wait(timeout=stretched(120)), 0, log.read_text())
                self.assertIn("runs on this Mac", log.read_text())
                self.assertIn("withdrawal-test-work-ran", (self.project / ".build/queuekeeper/check/run.log").read_text())
                self.assertFalse(self.waiting_there())

    def test_a_farm_only_wait_can_be_withdrawn_by_its_sender_request_during_an_offer(self):
        with farm_fixture.only("fake", "second"), patch.dict(os.environ, {"FAKE_ALIASES": "second"}), \
                self.busy_mac(kind="--whole-host"), self.declining_lane("--offload-wait") as (dispatcher, journal, log):
            queue = Path(os.environ["HEAVY_SLOT_DIR"]) / resources.QUEUE
            waiter, = json.loads(queue.read_text())["waiters"]
            self.assertEqual(waiter["offerDispatch"], journal)
            observed = [item for item in offload_host.admissions_now()["waiters"] if item["request"] == waiter["request"]]
            self.assertTrue(observed[0]["withdrawable"])
            self.assertEqual(observed[0]["offerDispatch"], journal)
            self.assertFalse(waiter.get("withdrawRequested", False))
            request = waiter["request"]
            with patch.object(resources, "withdrawal_owner", return_value={"shellSession": 1, "sessionStart": "x"}):
                status, output, error = self.qk("admissions", "withdraw", request)
            self.assertEqual(status, 1, output + error)
            self.assertIn("not owned by this session", output)
            status, output, error = self.qk("admissions", "withdraw", request)
            self.assertEqual(status, 0, output + error)
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), resources.BUSY, log.read_text())
            self.assertIn("no further offer or local admission", log.read_text())
            self.assertNotIn("withdrawal-test-work-ran", log.read_text())
            self.assertFalse(queue.exists())
            self.assertFalse(self.waiting_there())

    def test_a_declining_offer_on_an_older_toolkit_refuses_withdrawal_without_cancelling(self):
        source = self.toolkit / "src/python/queuekeeper/resources.py"
        text = source.read_text()
        old = text.replace('    parser.add_argument("--offer-withdrawal", action="store_true", help=argparse.SUPPRESS)\n', '')
        self.assertNotEqual(old, text)
        source.write_text(old)
        commit_all(self.toolkit)
        with self.busy_here(), self.busy_mac(kind="--whole-host"), self.declining_lane() as (dispatcher, journal, log):
            status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("--offer-withdrawal", output)
            self.assertIsNone(dispatcher.poll())
            self.assertTrue(self.waiting_there())
            self.assertNotIn("withdrawal-test-work-ran", log.read_text())

    def test_a_dispatch_s_older_toolkit_refuses_the_bound_withdrawal_without_stopping_the_run(self):
        source = self.toolkit / "src/python/queuekeeper/resources.py"
        text = source.read_text()
        # The earlier receiving toolkit accepts --session-of but does not know --dispatch-id.
        old = text.replace('    parser.add_argument("--dispatch-id", help=argparse.SUPPRESS)\n', '')
        self.assertNotEqual(old, text)
        source.write_text(old)
        commit_all(self.toolkit)
        with self.busy_mac(kind="--whole-host"), \
                self.dispatched_admit(sys.executable, "-c", "print('work ran')") as (dispatcher, journal, log):
            self.wait_for(self.waiting_there, "the request never waited there")
            before = self.waiting_there()
            status, output, error = self.qk("admissions", "withdraw", journal)
            self.assertEqual(status, 1, output + error)
            self.assertIn("does not withdraw a dispatched run's request", output)
            self.assertIn("--dispatch-id", output)
            self.assertIsNone(dispatcher.poll())
            self.assertEqual([row["request"] for row in self.waiting_there()],
                             [row["request"] for row in before])
            self.assertNotIn("work ran", log.read_text())

    def test_a_dispatch_s_request_already_admitted_there_is_reported_and_left_alone(self):
        marker = Path(self.temp.name) / "admitted.pid"
        command = ["import os, pathlib, time; "
                   f"pathlib.Path({str(marker)!r}).write_text(str(os.getpid())); time.sleep({stretched(60)})"]
        pid = None
        with self.dispatched_admit(sys.executable, "-c", *command) as (dispatcher, journal, log):
            try:
                self.wait_for(lambda: marker.exists() and marker.read_text().strip().isdigit(), "the command never ran")
                pid = int(marker.read_text())
                status, output, error = self.qk("admissions", "withdraw", journal)
                self.assertEqual(status, 1, output + error)
                self.assertIn(f"{journal} has already been admitted on fake. It was left alone.", output)
                os.kill(pid, 0)
                self.assertIsNone(dispatcher.poll())
            finally:
                self.reap(pid)
        # A recorded attempt against admitted work has no acceptance receipt. An ended dispatcher does not
        # acquire one just because the original session asks again.
        status, output, error = self.qk("admissions", "withdraw", journal)
        self.assertEqual(status, 1, output + error)
        self.assertIn("no durable withdrawal receipt was found", output)

    def test_a_dispatch_id_this_mac_does_not_know_is_refused_without_asking_another_mac(self):
        with patch.object(remote, "ssh", side_effect=AssertionError("asked another Mac")):
            status, output, error = self.qk("admissions", "withdraw", "20260101T000000Z-1-abcdef01")
        self.assertEqual(status, 1, output + error)
        self.assertIn("is known. Nothing was changed.", output)

    def farm_mac_waits_until_released(self):
        """Give the toolkit the fake other Mac receives an --if-free wait no test outlasts, so that the wait ends when
        the test ends what holds that Mac, not at FREE_WAIT (#335). The fake gets the text, so nothing patched in this
        process reaches it. A limit no longer found fails the test here, rather than leaving it fixed unnoticed."""
        free_wait(self.toolkit, 3600, self.free_wait)
        commit_all(self.toolkit)

    def busy_farm_mac(self):
        return self.busy_mac()

    def busy_here(self):
        return self.busy_mac("HEAVY_SLOT_DIR", "QUEUEKEEPER_GATE_LOCK_FILE")

    def quick_dispatcher(self, *arguments, first_wait=1):
        """Run the toolkit's launcher with shorter local admission waits and retry intervals.

        The shorter intervals apply to this dispatcher process. Both Macs still use real admission,
        and their holders stay busy until the test releases them.
        """
        launch = (
            "from pathlib import Path\n"
            "import runpy, sys\n"
            "sys.argv = sys.argv[1:]\n"
            "sys.path.insert(0, str(Path(sys.argv[0]).resolve().parents[1] / 'src/python'))\n"
            "from queuekeeper import remote\n"
            f"remote.FREE_WAIT = {first_wait}\n"
            "remote.OVERFLOW_WAIT = 2\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')"
        )
        return [sys.executable, "-c", launch, str(self.toolkit / "bin/qk"), "--project", str(self.project), *arguments]

    def waits_there(self, lane, phrase, release, hold=0, *, first_wait=1):
        """Run `qk run LANE` from a dispatcher of its own, call release once its output has said phrase
        and the dispatcher has gone on waiting for hold seconds more, and return its status and output
        once it has ended."""
        log = Path(self.temp.name) / "dispatch.log"
        with log.open("w") as output:
            dispatcher = subprocess.Popen(self.quick_dispatcher("run", lane, first_wait=first_wait),
                                          stdout=output, stderr=subprocess.STDOUT)
        try:
            self.until_said(log, phrase, dispatcher)
            time.sleep(hold)
            self.assertIsNone(dispatcher.poll(), log.read_text())
            self.assertFalse((self.project / ".build/queuekeeper" / lane).exists(), log.read_text())
            release()
            dispatcher.wait(timeout=stretched(300))
        finally:
            if dispatcher.poll() is None:
                dispatcher.kill()
                dispatcher.wait()
        return dispatcher.returncode, log.read_text()

    def ran_here(self, lane="gate"):
        receipt = json.loads((self.project / ".build/queuekeeper" / lane / "source.json").read_text())
        self.assertIn(f"Ran 2 tests in {self.project.resolve()}",
                      (self.project / ".build/queuekeeper" / lane / "run.log").read_text())
        return receipt

    def test_a_filtered_run_whose_tests_cancel_for_a_corpus_its_lane_does_not_set_is_unmeasured_on_the_farm_mac(self):
        # historical issue 285. The same tests on the same other Mac, as a plain lane and as a gate that exports the
        # corpus's variable itself, as ExampleLibrary's check-all.sh sources what its corpus fetch printed.
        tests = ("import os\nfor name in 'ab':\n"
                 "    print('-> Test %s()' % name + (' passed after 0.001 seconds.' if os.environ.get('FAKE_CORPUS') else\n"
                 "        ' was cancelled after 0.001 seconds: \"Set FAKE_CORPUS for the admitted corpus.\"'))\n"
                 "print('Test run with 2 tests in 1 suite passed after 0.001 seconds.')\n")
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"]["corpus"] = {"command": [sys.executable, "-c", tests], "resource": "heavy"}
        settings["lanes"]["corpus-gate"] = {"command": ["env", "FAKE_CORPUS=pinned", sys.executable, "-c", tests],
                                            "resource": "heavy"}
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        for lane, expect, code, outcome in [("corpus", "2", lane_results.UNMEASURED, "unmeasured"),
                                            ("corpus-gate", "2", 0, "passed"), ("corpus", "3", 2, "failed")]:
            with self.subTest(lane=lane, expect=expect):
                status, output, error = self.run_here("--expect", expect, lane, "--", "--filter", "Corpus")
                self.assertEqual(status, code, output + error)
                receipt = json.loads((self.project / ".build/queuekeeper/remote" / lane / "source.json").read_text())
                self.assertEqual((receipt["ranOn"], receipt["result"]["receipt"]["outcome"]), ("fake", outcome))
                self.assertFalse((self.project / ".build/queuekeeper" / lane).exists())
                if code == lane_results.UNMEASURED:
                    cause = receipt["result"]["receipt"]["unmeasured"]
                    self.assertEqual(cause[0], "Expected exactly 2 executed tests; observed 0 (2 skipped, which do not "
                                     "count). --expect 2 counts executed tests, not skipped or canceled ones: 0 "
                                     "executed and 2 skipped, 2 selected, 2 fewer executed than the 2 expected")
                    self.assertIn("Set FAKE_CORPUS for the admitted corpus.", cause[1])

    def test_every_lane_is_admitted_and_offered_to_the_farm_mac_first_light_ones_included(self):
        # The owner's decision, 2026-11-07: first come, first served, another Mac first,
        # and no light exception. fail says "light" and fails with 3; an unmarked lane is heavy work too.
        lanes = json.loads((self.project / "queuekeeper.json").read_text())
        lanes["lanes"]["unmarked"] = {"command": [sys.executable, "-c", "print('Ran 1 tests')"]}
        (self.project / "queuekeeper.json").write_text(json.dumps(lanes))
        for lane, expected in [("fail", 3), ("unmarked", 0)]:
            with self.subTest(lane):
                status, output, error = self.run_here(lane)
                self.assertEqual(status, expected, output + error)
                receipt = json.loads((self.project / ".build/queuekeeper/remote" / lane / "source.json").read_text())
                self.assertEqual((receipt["ranOn"], receipt["host"]), ("fake", "fake"))
                self.assertFalse((self.project / ".build/queuekeeper" / lane).exists())
                # Another Mac admitted it, as it admits a heavy lane sent there: its wait in the queue there.
                self.assertIsInstance(receipt["result"]["receipt"]["queueSeconds"], float)
        # While another Mac has no spare capacity, this Mac admits it, and the receipt says why.
        shutil.rmtree(self.project / ".build/queuekeeper/fail", ignore_errors=True)
        with self.busy_farm_mac():
            status, output, error = self.run_here("fail")
        self.assertEqual(status, 3, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/fail/source.json").read_text())
        self.assertEqual(receipt["ranOn"], "this Mac")
        self.assertTrue(receipt["hereBecause"].startswith("exclusive work holds fake: "), receipt)
        # Admitted here: its wait in this Mac's queue is recorded, and the policy was refreshed for it.
        self.assertIsInstance(receipt["queueSeconds"], float)
        self.assertEqual(receipt["policy"], "policy")
        # A self lane, whose script admits each of its parts, runs here unadmitted, with no policy refresh.
        status, output, error = self.run_here("own")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/own/source.json").read_text())
        self.assertEqual((receipt["ranOn"], receipt["policy"]), ("this Mac", None))
        self.assertNotIn("queueSeconds", receipt)

    def test_a_wait_for_admission_on_the_farm_mac_comes_back_to_the_lanes_record_here(self):
        """historical issue 309: no Mac has spare capacity, so the lane is offered to another Mac, whose
        admission keeps it waiting behind exclusive work; meanwhile this Mac's record says so and names the Mac. The
        record is gone once the lane has run. The wait lasts until this test has seen it and ends the exclusive work
        (#335): at the real FREE_WAIT another Mac would decline after 5 s, whether or not the record had been read."""
        record = remote.lane_wait.path_of(self.project, "gate")
        log = Path(self.temp.name) / "dispatch.log"
        there = lambda state: state and state.get("kind") == "admission" and state.get("mac") != "this Mac"
        self.farm_mac_waits_until_released()
        dispatcher = None
        with self.busy_here(), log.open("w") as output:
            try:
                with self.busy_farm_mac():
                    dispatcher = subprocess.Popen([sys.executable, str(self.toolkit / "bin/qk"), "--project",
                                                   str(self.project), "run", "gate"], stdout=output, stderr=subprocess.STDOUT,
                                                  preexec_fn=host_isolation.default_signals)
                    deadline, found = time.monotonic() + stretched(120), None
                    while time.monotonic() < deadline and dispatcher.poll() is None:
                        found = remote.lane_wait.current(record)
                        if there(found): break
                        time.sleep(0.02)
                    self.assertTrue(there(found), f"exit {dispatcher.poll()}, found {found}: {log.read_text()}")
                    said = remote.lane_wait.words(found)
                    self.assertIn("admission on fake: ", said)
                    self.assertIn("exclusive", said)
                    self.assertEqual(found["mac"], "fake")
            except BaseException:
                if dispatcher is not None:
                    dispatcher.terminate()
                    dispatcher.wait(timeout=stretched(60))
                raise
            # The exclusive work has ended, and with it the wait: another Mac runs the lane, as this Mac is still held.
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), 0, log.read_text())
        self.assertFalse(record.exists(), log.read_text())
        receipt = json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
        self.assertEqual((receipt["ranOn"], receipt["host"]), ("fake", "fake"))
        # Negative control: free, it waited for nothing.
        status, output, error = self.qk("run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertFalse(remote.lane_wait.path_of(self.project, "check").exists())
        self.assertNotIn(remote.lane_wait.VARIABLE, os.environ)

    def test_a_busy_farm_mac_sends_the_lane_to_this_mac_when_this_mac_admits_it(self):
        # Exclusive work holds another Mac, which its capacity reading shows before anything is offered: the
        # lane runs here at once, and the receipt says what held another Mac.
        with self.busy_farm_mac():
            status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        busy = "exclusive work holds fake: "
        self.assertIn(f"queuekeeper: trying gate on this Mac: {busy}", error)
        self.assertNotIn("remote: sending", error)
        receipt = self.ran_here()
        self.assertEqual(receipt["ranOn"], "this Mac")
        self.assertTrue(receipt["hereBecause"].startswith(busy), receipt["hereBecause"])
        self.assertIn("signal.pause()", receipt["hereBecause"])
        # Its wait in this Mac's queue, as a run on another Mac's receipt gives it there.
        self.assertIsInstance(receipt["queueSeconds"], float)
        # Nothing was offered there: no result of another Mac's is kept.
        self.assertFalse((self.project / ".build/queuekeeper/remote/gate").exists())
        # Another Mac its reading shows free may still decline the lane as busy once it is offered: one whose
        # every checkout is in use. This Mac takes it then, as before the reading.
        # Another Mac whose every checkout is in use is busy too.
        shutil.rmtree(self.project / ".build/queuekeeper/gate")
        base = self.home / remote.ROOT / "checkouts/example"
        base.mkdir(parents=True, exist_ok=True)
        locks = [os.open(base / f"{slot}.lock", os.O_RDWR | os.O_CREAT, 0o644) for slot in range(remote.CHECKOUTS)]
        try:
            for lock in locks: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            status, output, error = self.run_here("gate")
        finally:
            for lock in locks: os.close(lock)
        self.assertEqual(status, 0, output + error)
        busy = "fake is busy: fake did not take it: every checkout of example is in use"
        self.assertIn(f"queuekeeper: trying gate on this Mac: {busy}", error)
        self.assertIn("remote: sending", error)
        self.assertEqual(self.ran_here()["hereBecause"], busy)
        entries, _unreadable = resources.read_log()
        admitted = [entry for entry in entries if entry["event"] == "admitted"]
        self.assertEqual(admitted[-1]["placement"], {"offered": True, "because": busy})
        self.assertEqual(resources.placed(admitted[-1]), ("declined", busy))
        # The negative control: free, another Mac takes it.
        shutil.rmtree(self.project / ".build/queuekeeper/gate")
        self.assertEqual(self.run_here("gate")[0], 0)
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        self.assertTrue((self.project / ".build/queuekeeper/remote/gate/source.json").exists())

    def test_a_farm_mac_over_its_cpu_limit_takes_one_job_where_nothing_admitted_runs_and_no_more(self):
        """The owner's decision, 2026-11-17 (vocaro/queuekeeper#211): a Mac's CPU limit bounds every admission but its
        first. From 2026-11-07 until then a free guaranteed slot there was spare capacity however busy its CPU, and
        before that another Mac at or above its HEAVY_BUSY_LIMIT sent every lane to this Mac (#168, #200)."""
        # Both Macs over their limits with nothing admitted on either: each has room for one job, and another Mac,
        # over by less, the more headroom.
        with patch.dict(os.environ, {"FAKE_BUSY_LIMIT": "0", "HEAVY_BUSY_LIMIT": "-1000"}):
            status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("on this Mac", error)
        self.assertNotIn("no Mac has spare capacity", error)
        self.assertIn("remote: sending", error)
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        self.assertEqual(json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())["ranOn"],
                         "fake")
        # Over its limit while this Mac is under its own, another Mac still has room, and less headroom: the Mac
        # with the most takes the lane, which is this Mac, with nothing offered (vocaro/queuekeeper#211, step 3).
        shutil.rmtree(self.project / ".build/queuekeeper/remote/gate")
        with patch.dict(os.environ, {"FAKE_BUSY_LIMIT": "0"}):
            status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("no Mac has spare capacity", error)
        self.assertNotIn("remote: sending", error)
        because = self.ran_here()["hereBecause"]
        self.assertRegex(because, r"^this Mac has the most headroom of the Macs with spare capacity, [\d.]+ points under "
                                  r"its CPU limit: fake [\d.]+ points over its CPU limit$")
        self.assertIn(f"queuekeeper: trying gate on this Mac: {because}", error)
        self.assertFalse((self.project / ".build/queuekeeper/remote/gate").exists())
        # Over its limit with admitted work running there, another Mac takes no more, though two of its guaranteed
        # slots are free: the lane goes to this Mac's queue, and nothing is offered.
        shutil.rmtree(self.project / ".build/queuekeeper/gate")
        with patch.dict(os.environ, {"FAKE_BUSY_LIMIT": "0"}), self.busy_mac(kind=None):
            status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        because = self.ran_here()["hereBecause"]
        self.assertRegex(because, r"^fake is busy \(CPU \d+% busy, at or above its HEAVY_BUSY_LIMIT=0%, set in the "
                                  r"environment\) and admitted work runs there, so it takes no more$")
        self.assertIn(f"queuekeeper: trying gate on this Mac: {because}", error)
        self.assertNotIn("remote: sending", error)
        # The positive control: under its limit beside the same work, it takes the lane.
        shutil.rmtree(self.project / ".build/queuekeeper/gate")
        with self.busy_mac(kind=None):
            status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertIn("remote: sending", error)
        self.assertEqual(json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())["ranOn"],
                         "fake")
        # The negative control: another Mac with no spare capacity by its slots sends the lane here.
        with self.busy_farm_mac():
            status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertIn("queuekeeper: trying gate on this Mac: exclusive work holds fake: ", error)
        self.assertEqual(self.ran_here()["ranOn"], "this Mac")

    def test_a_lane_that_needs_an_unlocked_screen_runs_only_where_the_screen_reads_unlocked(self):
        """historical issue 185: a lane that says "unlockedScreen": true goes to a Mac whose screen queuekeeper reads as
        unlocked, says where it fell back and what the screen read, and waits rather than run on a locked one. Each
        Mac's screen comes from a recording: another Mac's from FAKE_SCREEN_IOREG, this Mac's from its own."""
        original = (self.project / "queuekeeper.json").read_text()
        settings = json.loads(original)
        settings["lanes"]["gate"]["unlockedScreen"] = True
        (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
        # Another Mac locked by its idle time, this Mac unlocked: the lane runs here, and nothing is sent.
        with patch.dict(os.environ, {"FAKE_SCREEN_IOREG": str(SCREENS / "second-mac-locked-idle.plist")}):
            status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertRegex(error, r"queuekeeper: trying gate on this Mac: the lane needs an unlocked screen, and fake's is "
                                r"locked \(screen: locked \(console user owner, CGSSessionScreenIsLocked yes, "
                                r"IOConsoleLocked no\) on \S+ at \d\d:\d\d:\d\d\)")
        self.assertNotIn("remote: sending", error)
        self.assertRegex(error, r"queuekeeper: gate runs on this Mac \(\S+\), not another Mac: the lane needs an unlocked "
                                r"screen\b")
        self.assertRegex(error, r"queuekeeper: screen: unlocked \(console user owner, CGSSessionScreenIsLocked absent, "
                                r"IOConsoleLocked no\) on this Mac \(\S+\) at ")
        receipt = self.ran_here()
        self.assertEqual((receipt["ranOn"], receipt["screen"]["state"]), ("this Mac", "unlocked"))
        # The Macs locked: another Mac declines the offer before it takes a checkout, this Mac does not admit
        # the lane, and nothing runs anywhere, rather than a run left unmeasured.
        shutil.rmtree(self.project / ".build/queuekeeper/gate")
        with patch.dict(os.environ, {"FAKE_SCREEN_IOREG": str(SCREENS / "second-mac-locked-by-hand.plist"),
                                     offload_host.SCREEN_RECORDING: str(SCREENS / "this-mac-locked-idle.plist")}), \
                patch.object(cli, "SCREEN_POLL", 0.01):
            status, output, error = self.run_here("--if-free", "gate")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("fake did not take it: its screen is locked, and the lane needs it unlocked (screen: locked "
                      "(console user owner, CGSSessionScreenIsLocked yes, IOConsoleLocked yes)", error)
        self.assertRegex(error, r"queuekeeper: gate waits: the lane needs an unlocked screen, and this Mac \(\S+\)'s is locked "
                                r"\(screen: locked \(console user owner, CGSSessionScreenIsLocked yes, "
                                r"IOConsoleLocked no\)")
        self.assertIn("queuekeeper: gate not run: no Mac admitted it now; fake is busy: fake did not take it: "
                      "its screen is locked", error)
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        self.assertFalse((self.project / ".build/queuekeeper/remote/gate").exists())
        # The negative control: the lane without the declaration goes to the locked other Mac, as before.
        (self.project / "queuekeeper.json").write_text(original)
        with patch.dict(os.environ, {"FAKE_SCREEN_IOREG": str(SCREENS / "second-mac-locked-by-hand.plist")}):
            status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("screen", error)
        self.assertEqual(json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())["ranOn"],
                         "fake")

    def test_unlocked_screen_places_an_undeclared_lane_as_the_declaration_does(self):
        """historical issue 293: the merge queue runs a lane a locked screen left without a verdict as
        `qk run --unlocked-screen LANE`, which places it as "unlockedScreen": true does, though the lane does not
        say so: away from a locked other Mac, and nowhere while the Macs are locked. Without it the lane goes to
        the locked other Mac, as the declaration's own test's negative control shows."""
        with patch.dict(os.environ, {"FAKE_SCREEN_IOREG": str(SCREENS / "second-mac-locked-idle.plist")}):
            status, output, error = self.run_here("--unlocked-screen", "gate")
        self.assertEqual(status, 0, output + error)
        self.assertIn("queuekeeper: trying gate on this Mac: the lane needs an unlocked screen, and fake's is locked",
                      error)
        self.assertNotIn("remote: sending", error)
        receipt = self.ran_here()
        self.assertEqual((receipt["ranOn"], receipt["screen"]["state"]), ("this Mac", "unlocked"))
        shutil.rmtree(self.project / ".build/queuekeeper/gate")
        with patch.dict(os.environ, {"FAKE_SCREEN_IOREG": str(SCREENS / "second-mac-locked-by-hand.plist"),
                                     offload_host.SCREEN_RECORDING: str(SCREENS / "this-mac-locked-idle.plist")}), \
                patch.object(cli, "SCREEN_POLL", 0.01):
            status, output, error = self.run_here("--if-free", "--unlocked-screen", "gate")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("its screen is locked, and the lane needs it unlocked", error)
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        self.assertFalse((self.project / ".build/queuekeeper/remote/gate").exists())
        # The control: the same Macs, without the option, and the lane goes to the locked other Mac.
        with patch.dict(os.environ, {"FAKE_SCREEN_IOREG": str(SCREENS / "second-mac-locked-by-hand.plist")}):
            status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("screen", error)
        self.assertEqual(json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())["ranOn"],
                         "fake")

    def test_a_whole_host_lane_passes_two_loaded_macs_of_three_and_runs_in_the_third_s_own_home(self):
        """A farm of three Macs, each with a home, a queue and a device record of its own: the first two each have
        a guaranteed slot busy, which a whole-host lane needs free, so the lane starts at once on the idle third, in
        that Mac's checkout, and waits for neither of the others nor for this Mac."""
        homes = durable_scratch()
        self.addCleanup(homes.cleanup)
        root = Path(homes.name)
        for name in ("mini", "rented"):
            (root / name).mkdir()
            (root / f"{name}.tmp").mkdir()
        farm_fixture.write("fake", farm_fixture.mac("mini", "Mini"), "rented")
        # The three read one real CPU, so each has a limit of its own: with room on all, the first has the most
        # headroom, as the first Mac of a farm whose Macs are equally busy has by the farm's order.
        for name, limit in (("fake", 4000), ("mini", 3000), ("rented", 2000)):
            (root / f"{name}.busy-limit").write_text(str(limit))
        of = lambda home: home / remote.ROOT / "checkouts/example/0/example"
        with patch.dict(os.environ, {"FAKE_HOMES": str(root), "FAKE_ALIASES": "mini rented",
                                     "MINI_SLOTS": str(root / "mini.slots"), "MINI_GATE": str(root / "mini.gate")}), \
                self.busy_mac(kind=None), self.busy_mac("MINI_SLOTS", "MINI_GATE", kind=None):
            status, output, error = self.run_here("suites")
            self.assertEqual(status, 0, output + error)
            receipt = json.loads((self.project / ".build/queuekeeper/remote/suites/source.json").read_text())
            self.assertEqual((receipt["ranOn"], receipt["host"], receipt["farmMac"]), ("rented", "rented", "rented"))
            self.assertIn("remote: sending", error)
            self.assertNotIn("on this Mac", error)
            # The negative control: a lighter heavy lane, which a free guaranteed slot serves, goes to the first Mac.
            status, output, error = self.run_here("gate")
            self.assertEqual(status, 0, output + error)
            first = json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
            self.assertEqual((first["ranOn"], first["host"]), ("fake", "fake"))
        self.assertTrue(of(root / "rented").is_dir())
        self.assertTrue(of(self.home).is_dir())
        self.assertFalse((root / "mini" / remote.ROOT).exists())
        self.assertFalse((self.project / ".build/queuekeeper/suites").exists())

    def test_a_whole_host_lane_goes_to_the_mac_whose_guaranteed_slots_are_all_free(self):
        """A gate marked wholeHost is a Mac's work: two never run on one Mac at once, while a lighter heavy lane
        still shares the Mac."""
        remote_receipt = lambda lane: json.loads((self.project / ".build/queuekeeper/remote" / lane / "source.json").read_text())
        with self.subTest("another Mac runs a whole-host lane"), self.busy_mac(kind="--whole-host"):
            # Any heavy lane then goes to this Mac, the whole-host lane and a lighter one alike.
            for lane in ["suites", "gate"]:
                status, output, error = self.run_here(lane)
                self.assertEqual(status, 0, output + error)
                receipt = self.ran_here(lane)
                self.assertTrue(receipt["hereBecause"].startswith("fake is running a whole-host lane: "),
                                receipt["hereBecause"])
                self.assertIn(f"queuekeeper: trying {lane} on this Mac: fake is running a whole-host lane: ", error)
                self.assertNotIn("remote: sending", error)
                self.assertFalse((self.project / ".build/queuekeeper/remote" / lane).exists())
                shutil.rmtree(self.project / ".build/queuekeeper" / lane)
        with self.subTest("another Mac runs a lighter heavy lane"), self.busy_mac(kind=None):
            # One guaranteed slot there is busy: the whole-host lane needs them all, so it comes here; the
            # negative control, a lighter heavy lane, shares another Mac.
            status, output, error = self.run_here("suites")
            self.assertEqual(status, 0, output + error)
            busy = "a whole-host lane needs every guaranteed slot of fake (HEAVY_SLOTS=3) free, and 1 is busy"
            self.assertIn(f"queuekeeper: trying suites on this Mac: {busy}", error)
            self.assertEqual(self.ran_here("suites")["hereBecause"], busy)
            self.assertFalse((self.project / ".build/queuekeeper/remote/suites").exists())
            status, output, error = self.run_here("gate")
            self.assertEqual(status, 0, output + error)
            self.assertNotIn("on this Mac", error)
            self.assertEqual(remote_receipt("gate")["ranOn"], "fake")
            self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
            shutil.rmtree(self.project / ".build/queuekeeper/suites")
        with self.subTest("this Mac runs a whole-host lane"), self.busy_mac("HEAVY_SLOT_DIR", "QUEUEKEEPER_GATE_LOCK_FILE",
                                                                             kind="--whole-host"):
            # Another Mac has its slots free: the whole-host lane goes there, as before.
            status, output, error = self.run_here("suites")
            self.assertEqual(status, 0, output + error)
            self.assertNotIn("on this Mac", error)
            self.assertEqual(remote_receipt("suites")["ranOn"], "fake")
            self.assertFalse((self.project / ".build/queuekeeper/suites").exists())
            # The Macs run one: the lane waits for whichever Mac admits it first, another Mac asked first and
            # declining it, since a whole-host lane never runs beside another on one Mac.
            shutil.rmtree(self.project / ".build/queuekeeper/remote/suites")
            with contextlib.ExitStack() as there:
                there.enter_context(self.busy_mac(kind="--whole-host"))
                status, output = self.waits_there("suites", "waits for whichever Mac admits it first", there.close)
            self.assertEqual(status, 0, output)
            self.assertIn("no Mac has spare capacity for suites now (fake is running a whole-host lane: ",
                          output)
            self.assertIn("; this Mac is running a whole-host lane: ", output)
            self.assertIn("queuekeeper: trying suites on this Mac: fake is busy: fake did not take it: its heavy-work "
                          "queue cannot take the lane now", output)
            self.assertEqual(remote_receipt("suites")["ranOn"], "fake")
            self.assertFalse((self.project / ".build/queuekeeper/suites").exists())

    def places_there(self):
        """The requests queued in another Mac's admission queue, as its queue file records them."""
        try: return json.loads((Path(os.environ["FAKE_SLOTS"]) / resources.QUEUE).read_text())["waiters"]
        except FileNotFoundError: return []

    def until(self, condition, what):
        deadline = time.monotonic() + stretched(60)
        while not condition():
            self.assertLess(time.monotonic(), deadline, what)
            time.sleep(0.05)

    def quick_places(self):
        """Give the toolkit that sends the lane a short wait between its readings of the Macs while it holds places
        there, so that a test does not wait out PLACED_WAIT. A wait no longer found fails the test here."""
        path = self.toolkit / "src/python/queuekeeper/remote.py"
        source, fixed = path.read_text(), f"PLACED_WAIT = {remote.PLACED_WAIT}\n"
        self.assertIn(fixed, source)
        path.write_text(source.replace(fixed, "PLACED_WAIT = 1\n"))
        commit_all(self.toolkit)

    def test_a_full_checkout_pool_does_not_keep_its_owners_behind_a_remote_gate(self):
        """#635: an older gate needs the checkout of a later, not-yet-admitted dispatch."""
        with contextlib.ExitStack() as cleanup:
            for slot in range(1, remote.CHECKOUTS): cleanup.callback(self.hold_slot(slot))
            identity = uuid.uuid4().hex
            arrived = time.time() - 120
            places = remote.Places("suites", identity, "Example suites", arrived, ("fake",), every=0.2,
                                   checkout_pool={"project": "example", "count": remote.CHECKOUTS})
            cleanup.callback(places.leave)
            settings = json.loads((self.project / "queuekeeper.json").read_text())
            sent = {}

            def offer_gate():
                with resources.request_order(arrived, identity):
                    return remote.execute(self.project, settings, "fake", ["run", "--here", "--if-free", "suites"],
                                          lane="suites", decline=True, sent=sent)

            busy = cleanup.enter_context(contextlib.ExitStack())
            busy.enter_context(self.busy_mac())
            # The ordinary request takes the last checkout but has not started its command.
            process, log = self.slot_dispatcher("remote", "admit", "--checkout-slot", "0", "--timeout", "120",
                                                "--", sys.executable, "-c", "print('competing command ran')", cleanup=cleanup)
            self.await_condition(process, log, self.waiting_there)
            places.hold()
            self.until(lambda: any(row["identity"] == identity for row in self.places_there()), "gate place missing")
            # A capacity read must agree with actual admission. The old implementation fails here,
            # without waiting out the competing command's deadline.
            self.assertIsNone(remote.capacity_there("fake")["kept"])
            gate = next(waiter for waiter in remote.admissions_there("fake")["waiters"] if waiter["identity"] == identity)
            self.assertFalse(gate["holdsBack"])
            self.assertEqual(gate["reason"], "waiting for a usable remote checkout")
            with self.assertRaisesRegex(remote.Busy, "every checkout of example is in use"):
                offer_gate()
            original_arrival = sent["requestStarted"]
            self.assertFalse((self.project / ".build/queuekeeper/remote/suites/source.json").exists())
            busy.close()
            self.assertEqual(process.wait(timeout=stretched(30)), 0, log.read_text())
            self.assertIn("competing command ran", log.read_text())
            self.assertEqual(self.slot_receipt("admit")["result"]["slot"], 0)
            # The checkout is now free; host priority returns and another offer cannot steal it.
            self.assertIn("Example suites", remote.capacity_there("fake")["kept"])
            with self.assertRaisesRegex(remote.Busy, "kept for an earlier whole-host lane"):
                remote.execute(self.project, settings, "fake", ["run", "--here", "--if-free", "check"],
                               lane="check", decline=True, slot=0, slot_wait=0)
            self.assertEqual(offer_gate(), 0)
            result = self.slot_receipt("suites")["result"]
            self.assertEqual(result["slot"], 0)
            self.assertEqual(result["exitStatus"], 0)
            self.assertEqual(result["requestStarted"], original_arrival)
            self.assertEqual(result["receipt"]["project"]["revision"], self.commit)
            self.assertEqual(result["receipt"]["tests"], {"executed": 2, "skipped": 0})
            self.assertIn("provision", result["phases"])
            places.leave()
            self.assertEqual(self.places_there(), [])
            self.assertEqual(remote.capacity_there("fake")["busy"], [])
            with (self.checkout(0).parents[1] / "0.lock").open("r") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)

    def test_a_stopped_dispatch_waiting_for_a_gates_checkout_runs_nothing(self):
        with contextlib.ExitStack() as cleanup:
            for slot in range(1, remote.CHECKOUTS): cleanup.callback(self.hold_slot(slot))
            identity = uuid.uuid4().hex
            places = remote.Places("suites", identity, "Example suites", time.time() - 60, ("fake",), every=0.2,
                                   checkout_pool={"project": "example", "count": remote.CHECKOUTS})
            cleanup.callback(places.leave)
            places.hold()
            self.until(lambda: any(row["identity"] == identity for row in self.places_there()), "gate place missing")
            process, log = self.slot_dispatcher("remote", "run", "check", "--checkout-slot", "0", cleanup=cleanup)
            self.await_condition(process, log, lambda: "checkout slot 0 of example is kept for an earlier whole-host lane"
                                 in log.read_text())
            self.assertEqual(self.waiting_there(), [])
            process.send_signal(signal.SIGTERM)
            self.assertEqual(process.wait(stretched(60)), -signal.SIGTERM, log.read_text())
            receipt = self.slot_receipt()
            self.assertTrue(receipt["result"]["stopped"])
            self.assertIsNone(receipt["result"]["exitStatus"])
            self.assertIsNone(receipt["checkoutSlot"]["assigned"])
            self.assertFalse(self.checkout(0).exists())
            places.leave()
            self.assertEqual(self.places_there(), [])
            # No checkout or heavy owner remains from either wait; another command may run.
            status, output, error = self.qk("remote", "run", "check", "--checkout-slot", "0")
            self.assertEqual(status, 0, output + error)
            self.assertEqual(self.slot_receipt()["result"]["slot"], 0)
            self.assertEqual(remote.capacity_there("fake")["busy"], [])

    def test_the_places_of_a_waiting_lane_are_taken_renewed_and_given_up_on_the_farm_mac(self):
        """remote.Places against another Mac's own queue (vocaro/queuekeeper#211): a holder there, started over ssh,
        keeps a queued whole-host request of the lane's arrival, which this Mac's words renew."""
        identity = uuid.uuid4().hex
        with patch("sys.stderr", new_callable=StringIO) as said:
            places = remote.Places("suites", identity, "Example suites", time.time() - 90, ("fake",), every=0.2)
            self.addCleanup(places.leave)
            places.hold()
            self.until(self.places_there, "no place was taken on another Mac")
            [place] = self.places_there()
            self.assertEqual((place["identity"], place["wholeHost"], place["heldFor"]),
                             (identity, True, offload_host.mac_name()))
            self.assertEqual(place["label"], f"Example suites (waiting, sent by {offload_host.mac_name()})")
            self.assertAlmostEqual(place["queuedAt"], time.time() - 90, delta=stretched(30))
            # It is a queued request there and nothing else: no slot, no checkout, and none in this Mac's queue.
            self.assertFalse((Path(os.environ["FAKE_GATE"] + ".warm-push-guard")).exists())
            self.assertFalse((self.home / remote.ROOT / "checkouts").exists())
            self.assertFalse((resources.slot_directory() / resources.QUEUE).exists())
            # The keeper's words renew it.
            self.until(lambda: self.places_there() and self.places_there()[0]["seen"] > place["seen"], "the place was not renewed")
            # Away on an offer, the places are kept only while the lane's record says that no Mac has started it.
            with places.offering(), patch.object(remote.lane_wait, "taken_there", return_value=True):
                self.until(lambda: not self.places_there(), "the place outlived the lane's start on a Mac")
            # Still waiting after all, the lane takes its place again, at its arrival.
            self.until(lambda: places.hold() or self.places_there(), "the place was not taken again")
            # The holder there sets the arrival from the age it is sent, so it moves by the time the age takes to
            # arrive; a comparison by the minute failed when that crossed a minute's end. 45 s, half the lane's 90 s
            # wait, still tells its arrival from the time it was taken again.
            self.assertLess(abs(self.places_there()[0]["queuedAt"] - place["queuedAt"]), 45)
            places.leave()
            self.assertEqual(self.places_there(), [])
            self.assertEqual(places.holders, {})
        self.assertIn("queuekeeper: suites holds a place in fake's queue while it waits, so that its guaranteed slots drain "
                      "toward it: it runs on whichever Mac admits it first", said.getvalue())
        # A Mac that cannot be reached holds none, which is said once, and stops nothing.
        with patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}), patch("sys.stderr", new_callable=StringIO) as said:
            places = remote.Places("suites", identity, "Example suites", time.time(), ("fake",), every=0.1)
            self.addCleanup(places.leave)
            places.hold()
            self.until(lambda: "has no place" in said.getvalue(), "nothing said the place was not taken")
            time.sleep(0.5)
            places.leave()
        self.assertEqual(said.getvalue().count("queuekeeper: suites has no place in fake's queue, and is offered to it as "
                                               "before: it could not be reached, or its holder said nothing"), 1)
        self.assertEqual(self.places_there(), [])

    def shown_there(self, name):
        """Have another Mac's screen read as the recorded screen name from now on, whole at once: the file
        FAKE_SCREEN_IOREG names, which this sets on first use."""
        recording = Path(self.temp.name) / "second-mac-screen.plist"
        staged = recording.with_name("staged-screen.plist")
        shutil.copy(SCREENS / name, staged)
        os.replace(staged, recording)
        if os.environ.get("FAKE_SCREEN_IOREG") != str(recording):
            changed = patch.dict(os.environ, {"FAKE_SCREEN_IOREG": str(recording)})
            changed.start()
            self.addCleanup(changed.stop)

    def test_the_place_of_a_lane_that_needs_an_unlocked_screen_follows_the_farm_macs_screen(self):
        """vocaro/queuekeeper#214: a waiting gate that needs an unlocked screen took no place on another Mac, since a
        place on a locked Mac keeps its slots for a lane it cannot run. It has one now only while that Mac's screen
        reads unlocked, by the holder's own reading there."""
        identity = uuid.uuid4().hex
        self.shown_there("second-mac-locked-idle.plist")
        with patch("sys.stderr", new_callable=StringIO) as said:
            places = remote.Places("suites", identity, "Example suites", time.time() - 90, ("fake",), every=0.2, screen=True)
            self.addCleanup(places.leave)
            places.hold()
            none = ("queuekeeper: suites holds no place in fake's queue while that Mac's screen is locked "
                    "(CGSSessionScreenIsLocked), since the lane needs it unlocked: it takes its place there once the "
                    "screen reads unlocked")
            self.until(lambda: none in said.getvalue(), "nothing said that the locked Mac holds no place")
            # Renewed several times over, the locked Mac still holds none, and its holder still runs.
            time.sleep(1)
            self.assertEqual(self.places_there(), [])
            self.assertIsNone(places.holders["fake"].poll())
            self.assertNotIn("holds a place", said.getvalue())
            # Unlocked, the place is taken at the keeper's next word, at the lane's arrival.
            self.shown_there("second-mac-unlocked.plist")
            self.until(self.places_there, "no place was taken once another Mac's screen read unlocked")
            [place] = self.places_there()
            self.assertEqual((place["identity"], place["wholeHost"], place["heldFor"]), (identity, True, offload_host.mac_name()))
            self.assertAlmostEqual(place["queuedAt"], time.time() - 90, delta=stretched(30))
            self.until(lambda: "suites holds a place in fake's queue while it waits" in said.getvalue(), "the place was not said")
            # Locked again, it is given up, and said once more.
            self.shown_there("second-mac-locked-by-hand.plist")
            self.until(lambda: not self.places_there(), "the place outlived another Mac's lock")
            self.until(lambda: "screen is locked (CGSSessionScreenIsLocked and IOConsoleLocked)" in said.getvalue(),
                       "the lock was not said")
            places.leave()
            self.assertEqual(self.places_there(), [])
        self.assertEqual(said.getvalue().count(none), 1, said.getvalue())
        # A lane that does not need the screen keeps its place on the locked Mac, as before.
        with contextlib.redirect_stderr(StringIO()):
            places = remote.Places("suites", identity, "Example suites", time.time(), ("fake",), every=0.2)
            self.addCleanup(places.leave)
            places.hold()
            self.until(self.places_there, "a lane that needs no screen took no place on a locked Mac")
            places.leave()

    def test_a_waiting_lane_that_needs_an_unlocked_screen_takes_its_place_when_the_farm_mac_unlocks_and_runs_there(self):
        self.quick_places()
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"]["suites"]["unlockedScreen"] = True
        (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
        self.shown_there("second-mac-locked-idle.plist")
        seen = {}
        # A place is renewed every third of HEAVY_PLACE_SECONDS, which is when one comes back after an unlock.
        with patch.dict(os.environ, {"HEAVY_PLACE_SECONDS": "3"}), \
                contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_mac(kind=None))
            def release():
                # Locked, another Mac held nothing for the lane. Unlocked, the lane takes its place there, and runs
                # there once the slot that kept it out is free.
                seen["locked"] = self.places_there()
                self.shown_there("second-mac-unlocked.plist")
                self.until(self.places_there, "no place was taken once another Mac's screen read unlocked")
                seen["unlocked"] = self.places_there()
                there.close()
            status, output = self.waits_there("suites", "holds no place in fake's queue while that Mac's screen is locked",
                                              release)
        self.assertEqual(status, 0, output)
        self.assertEqual(seen["locked"], [])
        [place] = seen["unlocked"]
        self.assertEqual((place["wholeHost"], place["heldFor"]), (True, offload_host.mac_name()))
        self.assertIn("suites holds a place in fake's queue while it waits",
                      output.split("holds no place in fake's queue while that Mac's screen is locked")[1])
        receipt = json.loads((self.project / ".build/queuekeeper/remote/suites/source.json").read_text())
        self.assertEqual(receipt["ranOn"], "fake")
        self.assertFalse((self.project / ".build/queuekeeper/suites").exists())
        self.assertEqual(self.places_there(), [])

    def mac_settings(self, where, **settings):
        """Write a Mac's own settings, or with none take them away: this Mac's ("HEAVY_SLOT_DIR") or the other Mac's
        ("FAKE_SLOTS"), beside each one's limits file (offload_host.mac_settings)."""
        path = Path(os.environ[where]) / offload_host.MAC_SETTINGS
        path.parent.mkdir(parents=True, exist_ok=True)
        if settings: path.write_text(json.dumps(settings))
        else: path.unlink(missing_ok=True)
        return path

    def test_a_queue_retry_here_that_is_refused_by_changed_settings_gives_no_verdict(self):
        self.mac_settings("HEAVY_SLOT_DIR", takes={"wholeHost": False})
        with patch.dict(os.environ, {remote.QUEUE_GATE: remote.QUEUE_GATE_RETRY_HERE}):
            status, output, error = self.run_here("--here", "suites")
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertIn("the local retry cannot run here, and this Mac takes no whole-host gates", error)
        self.assertFalse((self.project / ".build/queuekeeper/suites").exists())

    def test_a_lane_runs_only_on_a_mac_whose_settings_take_its_kind(self):
        """The owner's decision, 2026-11-17 (vocaro/queuekeeper#211): a Mac's settings say which kinds of work it
        takes, and placement keeps to them on every Mac, the one a command starts on included."""
        remote_receipt = lambda lane: json.loads((self.project / ".build/queuekeeper/remote" / lane / "source.json").read_text())
        # The other Mac takes no whole-host gates: the gate runs here, and says why; ordinary work still goes there.
        there = self.mac_settings("FAKE_SLOTS", takes={"wholeHost": False})
        status, output, error = self.run_here("suites")
        self.assertEqual(status, 0, output + error)
        declined = f"fake takes no whole-host gates, by its settings ({there})"
        self.assertIn(declined, error)
        self.assertNotIn("remote: sending", error)
        self.assertIn(declined, self.ran_here("suites")["hereBecause"])
        status, output, error = self.run_here("gate")
        self.assertEqual((status, remote_receipt("gate")["ranOn"]), (0, "fake"), output + error)
        shutil.rmtree(self.project / ".build/queuekeeper/suites")
        # This Mac takes none and the other Mac does: the gate runs only there, however free this Mac is.
        self.mac_settings("FAKE_SLOTS")
        here = self.mac_settings("HEAVY_SLOT_DIR", takes={"wholeHost": False})
        status, output, error = self.run_here("suites")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"queuekeeper: suites runs only on fake (this Mac takes no whole-host gates, by its settings ({here}))",
                      error)
        self.assertEqual(remote_receipt("suites")["ranOn"], "fake")
        self.assertFalse((self.project / ".build/queuekeeper/suites").exists())
        # Asked to run it here, the lane is refused rather than run against the Mac's settings.
        status, output, error = self.run_here("--here", "suites")
        self.assertEqual(status, 2, output + error)
        self.assertIn(f"suites not run: it runs on this Mac (--here), and this Mac takes no whole-host gates, by its "
                      f"settings ({here})", error)
        # No Mac takes it: nothing runs, and each Mac's settings are named.
        self.mac_settings("FAKE_SLOTS", takes={"wholeHost": False})
        status, output, error = self.run_here("suites")
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertIn("queuekeeper: suites not run: it runs only on another Mac of the farm (this Mac takes no whole-host "
                      f"gates, by its settings ({here})), and no Mac takes it: fake takes no whole-host gates, by its "
                      f"settings ({there})", error)
        self.assertIn("queuekeeper: to fix it, have a Mac take it, in its mac-settings.json", error)
        self.assertFalse((self.project / ".build/queuekeeper/suites").exists())
        # A lane that says `here` and a Mac that declines its kind contradict each other: no verdict, and no run.
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"]["suites"]["here"] = "its goldens come from this Mac's GPU"
        (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
        status, output, error = self.run_here("suites")
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertIn("suites not run: it runs only on this Mac (the lane says: its goldens come from this Mac's GPU), "
                      "and this Mac takes no whole-host gates", error)
        del settings["lanes"]["suites"]["here"]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
        # The second gate of a queue's pair, asked to start now on a Mac other than the first gate's: on the other
        # Mac if it takes it now, and nowhere when that Mac is the one the first gate runs on.
        self.mac_settings("FAKE_SLOTS")
        status, output, error = self.run_here("--if-free", "suites")
        self.assertEqual((status, remote_receipt("suites")["ranOn"]), (0, "fake"), output + error)
        with patch.dict(os.environ, {remote.QUEUE_GATE: "1", remote.QUEUE_GATE_EXCLUDE: "fake"}):
            status, output, error = self.run_here("suites")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("the farm has no Mac but the one that gates the batch below it", error)

    def test_exclusive_work_and_model_runs_a_mac_declines_run_only_on_another_mac_that_can_start_them_now(self):
        here = self.mac_settings("HEAVY_SLOT_DIR", takes={"exclusive": False, "model": False})
        said = f"import os; print('ran for', os.environ.get({remote.DISPATCHER!r}) or 'nobody', flush=True)"
        for option, kind in (("--exclusive", "exclusive work"), ("--model", "model runs")):
            with self.subTest(option):
                # The other Mac takes it: the command runs there, sent by this Mac.
                status, output, error = self.admit_in(self.project, option, "--", sys.executable, "-c", said)
                self.assertEqual(status, 0, output + error)
                self.assertNotIn("ran for nobody", output)
                self.assertIn("ran for ", output)
                # Asked to run it here, it is refused rather than run against the Mac's settings.
                status, output, error = self.admit_in(self.project, option, "--here", "--", sys.executable, "-c", said)
                self.assertEqual(status, 2, output + error)
                self.assertIn(f"the command not run: it runs on this Mac (qk admit --here), and this Mac takes no {kind}, by its "
                              f"settings ({here})", error)
                # The other Mac cannot start it now: it is not run here, and ends as busy.
                with self.busy_farm_mac():
                    status, output, error = self.admit_in(self.project, option, "--", sys.executable, "-c", said)
                self.assertEqual(status, resources.BUSY, output + error)
                self.assertIn(f"queuekeeper: the command not run: this Mac takes no {kind}, by its settings ({here}), and "
                              "no other Mac took it: ", error)
                self.assertNotIn("ran for", output)
        # Ordinary work is none of those settings', and this Mac still admits it.
        with self.busy_farm_mac():
            status, output, error = self.admit_in(self.project, "--", sys.executable, "-c", said)
        self.assertEqual(status, 0, output + error)
        self.assertIn("queuekeeper: the command runs on this Mac", error)

    def test_a_one_off_command_requires_the_label_on_the_mac_that_runs_it(self):
        self.mac_settings("FAKE_SLOTS", labels=["gpu"])
        self.mac_settings("HEAVY_SLOT_DIR", labels=[])
        label = ("--label", "unity-license")
        command = (sys.executable, "-c", "print('started synthetic editor', flush=True)")
        for route in ((), ("--here",)):
            with self.subTest(route=route):
                status, stdout, error = self.admit_in(self.project, *route, *label, "--", *command)
                self.assertEqual(status, lane_results.UNMEASURED, stdout + error)
                self.assertNotIn("started synthetic editor", stdout)
                self.assertIn("lacks the label unity-license", error)
        with patch.object(remote, "execute", wraps=remote.execute) as dispatch:
            status, stdout, error = self.qk("remote", "admit", *label, "--", *command)
        dispatch.assert_not_called()
        self.assertEqual(status, lane_results.UNMEASURED, stdout + error)
        self.assertNotIn("started synthetic editor", stdout)
        self.assertIn("lacks the label unity-license", error)

        # An out-of-date capacity reading must not override the receiving Mac's own current settings.
        with patch.object(remote, "capacity_there", return_value={"labels": ["unity-license"]}):
            status, stdout, error = self.qk("remote", "admit", *label, "--", *command)
        self.assertEqual(status, lane_results.UNMEASURED, stdout + error)
        self.assertNotIn("started synthetic editor", stdout)
        self.assertIn("lacks the label unity-license", stdout + error)

        self.mac_settings("FAKE_SLOTS", labels=["unity-license"])
        said = f"import os; print('ran for', os.environ.get({remote.DISPATCHER!r}) or 'nobody', flush=True)"
        status, stdout, error = self.admit_in(self.project, *label, "--", sys.executable, "-c", said)
        self.assertEqual(status, 0, stdout + error)
        self.assertIn("ran for ", stdout)
        self.assertNotIn("ran for nobody", stdout)

        self.mac_settings("HEAVY_SLOT_DIR", labels=["unity-license"])
        status, stdout, error = self.admit_in(self.project, "--here", *label, "--", sys.executable, "-c", said)
        self.assertEqual(status, 0, stdout + error)
        receipt = json.loads((self.project / ".build/queuekeeper/admit/source.json").read_text())
        self.assertEqual((receipt["ranOn"], receipt["hereBecause"]), ("this Mac", "qk admit --here"))

    def test_a_one_off_command_requires_the_projects_labels_and_adds_its_own(self):
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["labels"] = ["unity-license"]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
        self.mac_settings("FAKE_SLOTS", labels=["gpu"])
        self.mac_settings("HEAVY_SLOT_DIR", labels=["gpu"])
        command = (sys.executable, "-c", "print('started synthetic editor', flush=True)")
        # No --label on the command: the project's label is required of the Mac that runs it, and --label adds to it.
        for options in ((), ("--label", "gpu")):
            with self.subTest(options=options):
                status, stdout, error = self.admit_in(self.project, "--here", *options, "--", *command)
                self.assertEqual(status, lane_results.UNMEASURED, stdout + error)
                self.assertNotIn("started synthetic editor", stdout)
                self.assertIn("lacks the label unity-license", error)
        self.mac_settings("HEAVY_SLOT_DIR", labels=["unity-license"])
        status, stdout, error = self.admit_in(self.project, "--here", "--", *command)
        self.assertEqual(status, 0, stdout + error)
        status, stdout, error = self.admit_in(self.project, "--here", "--label", "gpu", "--", *command)
        self.assertEqual(status, lane_results.UNMEASURED, stdout + error)
        self.assertIn("lacks the label gpu", error)

    def test_a_lane_runs_only_on_a_mac_that_has_the_labels_it_needs(self):
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"]["gate"]["labels"] = ["unity-license"]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
        remote_receipt = lambda: json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
        # Only the other Mac has the label: the lane runs there and never here.
        self.mac_settings("FAKE_SLOTS", labels=["unity-license", "gpu"])
        status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertIn("queuekeeper: gate runs only on fake (this Mac lacks the label unity-license that the work needs "
                      "(its labels: none, by its settings (", error)
        self.assertEqual(remote_receipt()["ranOn"], "fake")
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        shutil.rmtree(self.project / ".build/queuekeeper/remote/gate")
        # Only this Mac has it: the lane runs here, as one that says `here` does, and says which label kept it.
        self.mac_settings("FAKE_SLOTS", labels=["gpu"])
        self.mac_settings("HEAVY_SLOT_DIR", labels=["unity-license"])
        status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertIn("fake lacks the label unity-license that the work needs (its labels: gpu, by its settings (", error)
        self.assertIn("fake lacks the label unity-license", self.ran_here()["hereBecause"])
        self.assertFalse((self.project / ".build/queuekeeper/remote/gate").exists())
        shutil.rmtree(self.project / ".build/queuekeeper/gate")
        # Both have it: the lane is placed as any lane is.
        self.mac_settings("FAKE_SLOTS", labels=["unity-license"])
        status, output, error = self.run_here("gate")
        self.assertEqual((status, remote_receipt()["ranOn"]), (0, "fake"), output + error)
        self.assertNotIn("lacks the label", error)
        # Settings that cannot be read stop the lane rather than guess what the Mac takes.
        self.mac_settings("HEAVY_SLOT_DIR", labels="unity-license")
        status, output, error = self.run_here("gate")
        self.assertEqual(status, 2, output + error)
        self.assertIn("Invalid Mac settings", error)

    def test_a_dispatched_lane_checks_its_labels_on_the_receiver(self):
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"]["gate"]["labels"] = ["unity-license"]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        self.mac_settings("FAKE_SLOTS", labels=["unity-license"])
        earlier = remote.capacity_there("fake")
        self.mac_settings("FAKE_SLOTS", labels=[])
        # Explicit qualification may run before the receiving Mac has been labeled.
        status, output, error = self.qk("remote", "run", "gate", "--host", "fake")
        self.assertEqual(status, 0, output + error)
        for labels, expected, reason in (([], remote.MISCONFIGURED, "lacks the label unity-license"),
                                         ("unity-license", 2, "Invalid Mac settings"),
                                         (["unity-license"], 0, None)):
            with self.subTest(labels=labels), patch.object(remote, "capacity_there", return_value=earlier):
                self.mac_settings("FAKE_SLOTS", labels=labels)
                status, output, error = self.run_here("gate")
                self.assertEqual(status, expected, output + error)
                if reason is not None:
                    self.assertIn(reason, output + error)
                result = self.slot_receipt("gate")["result"]
                self.assertEqual(result["exitStatus"], expected)
                self.assertEqual("receipt" in result, expected == 0)

    def test_a_place_that_cannot_be_given_up_does_not_change_how_the_work_ended(self):
        places = remote.Places("suites", uuid.uuid4().hex, "Example suites", time.time(), ("fake",), every=0)
        with patch.object(places, "_release", side_effect=RuntimeError("the holder would not end")):
            places.leave()
        self.assertTrue(places.ended.is_set())
        offered = remote.Offer("suites", "`qk run --here suites`", lambda host, sent: 0, whole_host=True)
        offered.hosts, offered.host, offered.busy = ("fake",), "fake", "every checkout is in use"
        offered.place, offered.label = resources.Place(), "Example suites"
        with patch.object(remote.Places, "hold"), patch.object(remote.Places, "_release", side_effect=RuntimeError("no")), \
                patch.object(offered, "again", return_value=0), contextlib.redirect_stderr(StringIO()):
            self.assertEqual(remote.overflow(offered, lambda seconds: None, timeout=60), 0)

    def test_only_a_whole_host_lane_that_waits_takes_places_on_the_other_macs(self):
        place = resources.Place()
        def offered(**need):
            offer = remote.Offer("suites", "`qk run --here suites`", lambda host, sent: 0, **need)
            offer.hosts, offer.place, offer.label = ("fake", "studio"), place, "Example suites"
            return offer
        found = remote.places_for(offered(whole_host=True), False)
        self.assertEqual((found.identity, found.hosts, found.started), (place.identity, ("fake", "studio"), place.started))
        self.assertFalse(found.screen)
        # A lane that needs an unlocked screen takes them too, each kept only while its Mac's screen reads unlocked
        # (vocaro/queuekeeper#214).
        found = remote.places_for(offered(whole_host=True, screen=True), False)
        self.assertEqual((found.identity, found.hosts, found.screen), (place.identity, ("fake", "studio"), True))
        # Not an ordinary lane, exclusive work or work asked once; nor a farm with no Mac to ask, or work this Mac's
        # admission gave no place or label.
        for need in ({}, {"screen": True}, {"exclusive": True}, {"whole_host": True, "exclusive": True},
                     {"whole_host": True, "foreground": True}):
            self.assertIsNone(remote.places_for(offered(**need), False), need)
        self.assertIsNone(remote.places_for(offered(whole_host=True), True))
        for missing in ("hosts", "place", "label"):
            offer = offered(whole_host=True)
            setattr(offer, missing, None)
            self.assertIsNone(remote.places_for(offer, False), missing)

    def test_a_whole_host_lane_that_waits_takes_a_place_on_the_farm_mac_and_runs_there_once_its_slots_drain(self):
        """The owner's decision, 2026-11-17 (vocaro/queuekeeper#211): a gate that waits takes a place in the queue of
        each Mac that can run it and runs on the first to admit it. Until then it waited in this Mac's queue alone."""
        self.quick_places()
        remote_receipt = lambda lane: json.loads((self.project / ".build/queuekeeper/remote" / lane / "source.json").read_text())
        seen = {}
        with contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            # Exclusive work holds this Mac, and one heavy job a guaranteed slot of another Mac, which a whole-host
            # lane needs free: it waits for both.
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_mac(kind=None))
            def release():
                seen["places"] = self.places_there()
                there.close()
            status, output = self.waits_there("suites", "holds a place in fake's queue while it waits", release)
        self.assertEqual(status, 0, output)
        # While it waited, its place was a whole-host request in another Mac's queue, named for where it waits.
        [place] = seen["places"]
        self.assertEqual((place["wholeHost"], place["heldFor"]), (True, offload_host.mac_name()))
        self.assertIn("suites", place["label"])
        self.assertIn(f"(waiting, sent by {offload_host.mac_name()})", place["label"])
        # Its slots free, another Mac's reading did not count the lane's own place as a request queued ahead, and the
        # run sent there, its provision lane and then the lane, was admitted past that place.
        self.assertNotIn("kept for a whole-host lane queued ahead", output.split("holds a place in fake's queue")[1])
        self.assertEqual(remote_receipt("suites")["ranOn"], "fake")
        self.assertFalse((self.project / ".build/queuekeeper/suites").exists())
        # It ran once, and left no place behind.
        self.assertEqual(self.places_there(), [])
        self.assertFalse((resources.slot_directory() / resources.QUEUE).exists())

    def test_a_waiting_lane_admitted_here_gives_up_its_place_on_the_farm_mac_before_it_runs(self):
        self.quick_places()
        seen = {}
        with contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_mac(kind=None))
            def release():
                seen["places"] = self.places_there()
                here.close()
            status, output = self.waits_there("suites", "holds a place in fake's queue while it waits", release)
            # Another Mac's holder still runs: the lane ran here, and nothing is queued there for it any more.
            self.assertEqual(self.places_there(), [])
        self.assertEqual(status, 0, output)
        self.assertEqual(len(seen["places"]), 1)
        self.assertEqual(self.ran_here("suites")["ranOn"], "this Mac")
        self.assertFalse((self.project / ".build/queuekeeper/remote/suites").exists())

    def test_a_waiting_lane_whose_process_is_killed_leaves_no_place_on_the_farm_mac(self):
        self.quick_places()
        log = Path(self.temp.name) / "dispatch.log"
        with contextlib.ExitStack() as busy:
            busy.enter_context(self.busy_here())
            busy.enter_context(self.busy_mac(kind=None))
            with log.open("w") as output:
                dispatcher = subprocess.Popen([sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project),
                                               "run", "suites"], stdout=output, stderr=subprocess.STDOUT)
            try:
                # The place comes only after a whole offer to fake, a wait here and a second offer, about 20 s of
                # fixed waits and sends on an idle Mac, so a 60 s deadline read once ran out on a loaded one
                # (vocaro/queuekeeper#218). Bound a stall instead, watching the sends, fake's home and the log.
                progress = waiting.combined(waiting.files(self.project, self.toolkit, self.home / remote.ROOT),
                                            lambda: log.stat().st_size)
                placed = "holds a place in fake's queue"
                waiting.wait_until(lambda: placed in log.read_text() or dispatcher.poll() is not None, progress, stall=60)
                self.assertIn(placed, log.read_text(), "the lane took no place on another Mac")
                self.assertIsNone(dispatcher.poll(), log.read_text())
                self.assertEqual(len(self.places_there()), 1)
                # Killed, it says nothing more: its connection ends, and the holder takes the place out.
                dispatcher.kill()
                dispatcher.wait()
                self.until(lambda: not self.places_there(), "the place outlived the process that held it")
            finally:
                if dispatcher.poll() is None:
                    dispatcher.kill()
                    dispatcher.wait()

    def test_while_both_macs_are_busy_the_lane_runs_on_whichever_admits_it_first(self):
        waiting = "waits for whichever Mac admits it first"
        with self.subTest("another Mac"), contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            status, output = self.waits_there("gate", waiting, there.close)
            self.assertEqual(status, 0, output)
            self.assertIn(f"Ran 2 tests in {self.checkout(0).resolve()}",
                          (self.project / ".build/queuekeeper/remote/gate/run.log").read_text())
            self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
            # Offered again without a second snapshot, preparing connection or push.
            self.assertEqual(output.count("remote: sending "), 1, output)
            self.assertIn(" to fake again", output)
            # Its receipt keeps what the first offer's preparation cost.
            receipt = json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
            self.assertTrue(receipt["preparation"]["offeredAgain"])
            self.assertEqual([sent["status"] for sent in receipt["preparation"]["sends"]], [0, 0])
            self.assertIn("remote: sent at the first offer, after staging ", output)
        shutil.rmtree(self.project / ".build/queuekeeper/remote/gate")
        with self.subTest("this Mac"), contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            status, output = self.waits_there("gate", waiting, here.close)
            self.assertEqual(status, 0, output)
            receipt = self.ran_here()
            self.assertTrue(receipt["hereBecause"].startswith("fake is busy: "), receipt)
            self.assertFalse((self.project / ".build/queuekeeper/remote/gate").exists())

    def test_a_lane_this_mac_takes_after_sending_a_snapshot_runs_only_the_tree_it_sent(self):
        # historical issue 79: a session removed a file after the snapshot went, and this Mac then ran
        # the lane over the tree without it.
        # Both holders stay busy until the dispatcher says both Macs declined. Make one real admission
        # attempt on each Mac before releasing the local holder.
        free_wait(self.toolkit, 0, self.free_wait)
        commit_all(self.toolkit)
        self.work_in_progress()
        waiting, lane = "waits for whichever Mac admits it first", self.project / ".build/queuekeeper/gate"

        def fall_back(release):
            return self.waits_there("gate", waiting, release, first_wait=0)

        with self.subTest("unchanged"), contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            status, output = fall_back(here.close)
            self.assertEqual(status, 0, output)
            receipt = self.ran_here()
            sent = re.search(r"remote: sending (\w+), a snapshot of the working tree", output).group(1)
            self.assertTrue(receipt["sent"].startswith(sent), receipt)
            # The tree the run read, as it stood once admitted.
            self.assertEqual(receipt["project"], config.source_identity(self.project))
        shutil.rmtree(lane)
        with self.subTest("changed"), contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                (self.project / "new.txt").unlink()
                (self.project / "edited.txt").write_text("edited again\n")
                here.close()
            # vocaro/queuekeeper#136: the lane refused here, exit 2, after its wait for a slot. It runs what was sent.
            status, output = fall_back(change)
            self.assertEqual(status, 0, output)
            self.assertNotIn("not run on this Mac", output)
            self.assertIn("queuekeeper: gate runs on this Mac from what was sent, ", output)
            self.assertIn("since the working tree changed after ", output)
            self.assertIn("D\tnew.txt", output)
            # It ran in a worktree of the commit sent, under the main checkout's name, after its provision lane.
            log = (lane / "run.log").read_text()
            ran = Path(re.search(r"^Ran 2 tests in (.+)$", log, re.M).group(1))
            self.assertEqual(ran.name, self.project.name)
            self.assertTrue(ran.parent.name.startswith(remote.SENT_TREE_PREFIX), ran)
            self.assertTrue((lane / "provision.log").exists(), output)
            # The session's edits stay, and the worktree and its directory are gone.
            self.assertFalse((self.project / "new.txt").exists())
            self.assertEqual((self.project / "edited.txt").read_text(), "edited again\n")
            self.assertFalse(ran.parent.exists())
            worktrees = [line for line in git(self.project, "worktree", "list", "--porcelain").splitlines()
                         if line.startswith("worktree ")]
            self.assertEqual(worktrees, [f"worktree {self.project.resolve()}"])
            # Its receipt, in the session's checkout, names the tree the run read: the commit sent, with no changes.
            receipt = json.loads((lane / "source.json").read_text())
            sent = re.search(r"remote: sending (\w+), a snapshot of the working tree", output).group(1)
            self.assertTrue(receipt["sent"].startswith(sent), receipt)
            self.assertEqual(receipt["project"]["revision"], receipt["sent"])
            self.assertEqual(receipt["sentTree"]["checkout"], str(ran))
            self.assertEqual(receipt["sentTree"]["moved"][0]["tree"], "working tree")
            self.assertIn("D\tnew.txt", receipt["sentTree"]["moved"][0]["changes"])
            self.assertEqual((receipt["exitStatus"], receipt["outcome"]), (0, "passed"))
            # A snapshot is no commit's run, so it is not kept by commit as one.
            self.assertFalse((remote.store(self.project) / receipt["sent"] / "gate.json").exists())
        (self.project / "edited.txt").write_text("edited\n")
        shutil.rmtree(lane)
        (self.project / "new.txt").write_text("new\n")
        # A change to the toolkit's snapshot does not stop the lane, which runs with the
        # toolkit that was sent: a session editing Queuekeeper's checkout voided the gate it ran (vocaro/queuekeeper#33).
        settings = self.toolkit / "queuekeeper.json"
        settings.write_text(settings.read_text() + "\n")
        sent_settings = settings.read_text()
        project_settings = json.loads((self.project / "queuekeeper.json").read_text())
        project_settings["lanes"]["gate"]["command"] = [
            sys.executable, "-c", "import os; root = os.environ['QUEUEKEEPER_ROOT']; print('Ran 2 tests in', os.getcwd()); "
            "print('toolkit', root); print('settings', repr(open(os.path.join(root, 'queuekeeper.json')).read()))"]
        (self.project / "queuekeeper.json").write_text(json.dumps(project_settings, indent=2))
        with self.subTest("toolkit changed"), contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                settings.write_text(sent_settings + "\n")
                here.close()
            status, output = fall_back(change)
            self.assertEqual(status, 0, output)
            self.assertNotIn("not run on this Mac", output)
            self.assertIn("queuekeeper: gate runs on this Mac with the toolkit that was sent, ", output)
            self.assertIn("M\tqueuekeeper.json", output)
            receipt = self.ran_here()
            log = (lane / "run.log").read_text()
            # It read the toolkit as sent, from a worktree of it that is gone once the lane has ended.
            toolkit = Path(re.search(r"^toolkit (.+)$", log, re.M).group(1))
            self.assertEqual(toolkit.name, self.toolkit.name)
            self.assertTrue(toolkit.parent.name.startswith(remote.SENT_TREE_PREFIX), toolkit)
            self.assertIn(f"settings {sent_settings!r}", log)
            self.assertFalse(toolkit.parent.exists())
            self.assertEqual(settings.read_text(), sent_settings + "\n")
            worktrees = [line for line in git(self.toolkit, "worktree", "list", "--porcelain").splitlines()
                         if line.startswith("worktree ")]
            self.assertEqual(worktrees, [f"worktree {self.toolkit.resolve()}"])
            self.assertEqual(receipt["sentToolkit"]["toolkit"], str(toolkit))
            self.assertIn("M\tqueuekeeper.json", receipt["sentToolkit"]["changes"])
            # The project's tree is the one sent, as it stood once admitted.
            self.assertEqual(receipt["project"], config.source_identity(self.project))
        shutil.rmtree(lane)
        commit_all(self.toolkit)
        commit = commit_all(self.project)
        with self.subTest("changed after a commit was sent"), contextlib.ExitStack() as here, \
                contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                (self.project / "notes.txt").write_text("a session edited this meanwhile\n")
                here.close()
            status, output = fall_back(change)
            self.assertEqual(status, 0, output)
            self.assertIn(f"queuekeeper: gate runs on this Mac from what was sent, {commit[:12]}, ", output)
            self.assertIn("A\tnotes.txt", output)
            receipt = json.loads((lane / "source.json").read_text())
            self.assertEqual((receipt["sent"], receipt["project"]["revision"]), (commit, commit))
            # The run read the commit and none of the session's edit, so its pass is kept as that commit's.
            kept = json.loads((remote.store(self.project) / commit / "gate.json").read_text())
            self.assertEqual((kept["commit"], kept["result"]["exitStatus"]), (commit, 0))
            self.assertEqual((self.project / "notes.txt").read_text(), "a session edited this meanwhile\n")

    def test_a_lane_run_from_what_was_sent_builds_and_runs_there_and_changes_nothing_in_the_session_tree(self):
        # vocaro/queuekeeper#136: every step of the lane runs in the worktree of what was sent, with the toolkit
        # that was sent, and what it changes there goes with the worktree.
        self.work_in_progress()
        python, waiting = sys.executable, "waits for whichever Mac admits it first"
        where = "import os; print('Ran 2 tests in', os.getcwd())"
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"].update({
            # Says the toolkit it was given, edits a tracked file and writes a new one.
            "built": {"command": [python, "-c", where + "; root = os.environ['QUEUEKEEPER_ROOT']; print('toolkit', root); "
                                  "print('real', os.path.realpath(root)); "
                                  "print('settings', repr(open(os.path.join(root, 'queuekeeper.json')).read())); "
                                  "open('edited.txt', 'a').write('by the lane\\n'); open('made.txt', 'w').write('made\\n')"],
                      "compileFirst": [python, "-c", "import os; print('compiled in', os.getcwd())"],
                      "resource": "heavy", "minimumTests": 2},
            "one": {"command": [python, "-c", where], "resource": "heavy", "minimumTests": 2},
            "two": {"command": [python, "-c", where], "resource": "heavy", "minimumTests": 2},
            "pair": {"parallel": ["one", "two"], "resource": "heavy"}})
        (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
        toolkit_settings = self.toolkit / "queuekeeper.json"
        sent_settings = toolkit_settings.read_text()
        with self.subTest("a compileFirst lane, the project and the toolkit both changed"), \
                contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                (self.project / "new.txt").unlink()
                toolkit_settings.write_text(sent_settings + "\n")
                here.close()
            status, output = self.waits_there("built", waiting, change)
            self.assertEqual(status, 0, output)
            self.assertIn("queuekeeper: built runs on this Mac from what was sent, ", output)
            self.assertRegex(output, r"since the working tree changed after \w+ was sent to another Mac:\nD\tnew.txt; "
                                     r"the toolkit's working tree changed after \w+ was sent to another Mac:\n"
                                     r"M\tqueuekeeper.json")
            lane = self.project / ".build/queuekeeper/built"
            log = (lane / "run.log").read_text()
            ran = Path(re.search(r"^Ran 2 tests in (.+)$", log, re.M).group(1))
            self.assertEqual(ran.name, self.project.name)
            self.assertTrue(ran.parent.name.startswith(remote.SENT_TREE_PREFIX), ran)
            # Its build ran there too, in the lane's one admission, and its output is kept in the session's checkout.
            self.assertIn(f"compiled in {ran}", (lane / "compile.log").read_text())
            # The toolkit beside it is a worktree of the toolkit as sent, not the checkout that changed.
            toolkit = Path(re.search(r"^toolkit (.+)$", log, re.M).group(1))
            self.assertEqual(toolkit, ran.parent / self.toolkit.name)
            self.assertEqual(re.search(r"^real (.+)$", log, re.M).group(1), str(toolkit))
            self.assertIn(f"settings {sent_settings!r}", log)
            self.assertEqual(toolkit_settings.read_text(), sent_settings + "\n")
            receipt = json.loads((lane / "source.json").read_text())
            self.assertEqual((receipt["sentTree"]["checkout"], receipt["sentTree"]["toolkit"]), (str(ran), str(toolkit)))
            self.assertEqual([moved["tree"] for moved in receipt["sentTree"]["moved"]],
                             ["working tree", "toolkit's working tree"])
            # What the lane changed in the worktree, in a tracked file and a new one, went with the worktree: nothing
            # is applied to the session's tree and no patch is kept, as from a lane another Mac runs.
            self.assertNotIn("applied", output)
            self.assertEqual((self.project / "edited.txt").read_text(), "edited\n")
            self.assertFalse((self.project / "made.txt").exists())
            self.assertFalse((self.project / remote.UNAPPLIED_DIRECTORY).exists())
            self.assertFalse(ran.parent.exists())
            self.assertEqual(self.worktrees(self.project), [f"worktree {self.project.resolve()}"])
            self.assertEqual(self.worktrees(self.toolkit), [f"worktree {self.toolkit.resolve()}"])
        with self.subTest("a lane group"), contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                (self.project / "notes.txt").write_text("a session edited this meanwhile\n")
                here.close()
            status, output = self.waits_there("pair", waiting, change)
            self.assertEqual(status, 0, output)
            self.assertIn("queuekeeper: pair runs on this Mac from what was sent, ", output)
            lane = self.project / ".build/queuekeeper/pair"
            receipt = json.loads((lane / "source.json").read_text())
            ran = Path(receipt["sentTree"]["checkout"])
            self.assertTrue(ran.parent.name.startswith(remote.SENT_TREE_PREFIX), ran)
            # Each of its lanes ran in the worktree, and its log is in the session's checkout.
            for name in ("one", "two"):
                self.assertIn(f"Ran 2 tests in {ran}", (lane / "lanes" / f"{name}.log").read_text())
            self.assertFalse(ran.parent.exists())
            self.assertEqual(self.worktrees(self.project), [f"worktree {self.project.resolve()}"])

    def test_a_concurrent_lane_using_its_sent_tree_keeps_all_results_in_its_run_directory(self):
        self.work_in_progress()
        with contextlib.ExitStack() as primary, contextlib.ExitStack() as here, self.busy_farm_mac():
            main_directory = cli.lane_directory(primary, self.project, "noted")
            here.enter_context(self.busy_here())

            def change():
                (self.project / "notes.txt").write_text("a session edited this meanwhile\n")
                here.close()

            status, output = self.waits_there("noted", "waits for whichever Mac admits it first", change)

        self.assertEqual(status, 0, output)
        runs = self.project / ".build/queuekeeper" / cli.RUNS / "noted"
        directory, = (path for path in runs.iterdir() if path.is_dir())
        receipt = json.loads((directory / "source.json").read_text())
        self.assertEqual(receipt["sent"], receipt["project"]["revision"])
        ran = Path(receipt["sentTree"]["checkout"])
        self.assertFalse(ran.parent.exists())
        self.assertFalse((self.project / ".build/provisioned").exists())
        self.assertEqual((directory / "results/note.txt").read_text(), "noted")
        self.assertIn("Ran 1 tests", (directory / "run.log").read_text())
        self.assertTrue((directory / "provision.log").is_file(), output)
        self.assertFalse(main_directory.exists())

    def test_a_lane_run_from_what_was_sent_does_not_run_when_its_provision_lane_fails_in_the_worktree(self):
        self.work_in_progress()
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"]["provision"]["command"] = [sys.executable, "-c", "print('no corpus'); raise SystemExit(4)"]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
        lane = self.project / ".build/queuekeeper/gate"
        with contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                (self.project / "notes.txt").write_text("a session edited this meanwhile\n")
                here.close()
            status, output = self.waits_there("gate", "waits for whichever Mac admits it first", change)
        # As a provision lane that fails in this checkout: this Mac's environment, and no verdict on the commit.
        self.assertEqual(status, remote.MISCONFIGURED, output)
        said = (lane / "provision.log").resolve()
        failed = re.search(r"queuekeeper: gate not run: this Mac \(.+\) could not provision its checkout: the provision "
                           r"lane exited 4 in the worktree of what was sent, (\S+), so gate did not run here; its log is "
                           + re.escape(str(said)) + r"\n", output)
        self.assertIsNotNone(failed, output)
        # The provision lane's own log went with the worktree, so the one named is what qk run said of it, kept here.
        self.assertIn("no corpus", said.read_text())
        self.assertFalse((lane / "run.log").exists())
        self.assertFalse((self.project / ".build/queuekeeper/provision").exists())
        ran = Path(failed.group(1))
        self.assertTrue(ran.parent.name.startswith(remote.SENT_TREE_PREFIX), ran)
        self.assertFalse(ran.parent.exists())
        self.assertEqual(self.worktrees(self.project), [f"worktree {self.project.resolve()}"])

    def test_a_lane_whose_worktree_of_what_was_sent_cannot_be_made_exits_2_naming_the_lane(self):
        # No commit of the project's: git refuses the worktree, as it does when the disk or the repository does.
        missing = "0123456789abcdef0123456789abcdef01234567"
        class Offered: sent = {"commit": missing}
        moved = [(self.project, missing, "working tree", "M\tnotes.txt")]
        receipt = {}
        with patch.object(remote, "moved_trees", return_value=moved), contextlib.redirect_stderr(StringIO()) as said, \
                contextlib.ExitStack() as stack:
            self.assertEqual(cli.admitted_tree(stack, self.project, "gate", Offered, receipt), 2)
        self.assertIn("queuekeeper: gate not run on this Mac: the working tree changed after 0123456789ab was sent to "
                      "another Mac:\nM\tnotes.txt\nqueuekeeper: and no worktree of what was sent could be made here: ",
                      said.getvalue())
        self.assertNotIn("sentTree", receipt)
        self.assertEqual(self.worktrees(self.project), [f"worktree {self.project.resolve()}"])

    # Fixed: the 8 s overflow wait is the behavior under test, and the Macs stay busy past it.
    @patch.object(remote, "OVERFLOW_TIMEOUT", 8)
    def test_a_lane_that_neither_mac_admits_in_time_runs_nowhere_and_if_free_asks_each_once(self):
        with self.busy_here(), self.busy_farm_mac():
            started = time.monotonic()
            status, output, error = self.run_here("gate")
            waited = time.monotonic() - started
            self.assertEqual(status, resources.BUSY, output + error)
            self.assertIn("queuekeeper: gate not run: no Mac admitted it in 8s; fake is busy: fake did not take "
                          "it", error)
            # What held this Mac's slots too, not another Mac's reason alone (#270).
            self.assertRegex(error, r"not run: no Mac admitted it in 8s; .*; this Mac's last wait: Resource queue busy"
                                    r".*; waited \d+s( on \S+)?; nothing ran\n")
            self.assertIn("waits for whichever Mac admits it first", error)
            self.assertGreaterEqual(waited, 8)
            status, output, error = self.run_here("--if-free", "gate")
            self.assertEqual(status, resources.BUSY, output + error)
            self.assertIn("queuekeeper: gate not run: no Mac admitted it now", error)
            self.assertNotIn(" again", error)
        for place in (".build/queuekeeper/gate", ".build/queuekeeper/remote/gate"):
            self.assertFalse((self.project / place).exists())

    def offline(self):
        """Each way another Mac cannot be reached, as a function that brings it about in an ExitStack,
        with what queuekeeper says of it."""
        def unresolved(stack):
            # RFC 6761: an .invalid name never resolves.
            stack.enter_context(patch.dict(os.environ, {"FAKE_HOSTNAME": "fake.invalid"}))

        def silent(stack):
            # A port nothing listens on refuses at once, as another Mac without sshd running does.
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as closed:
                closed.bind(("127.0.0.1", 0))
                port = closed.getsockname()[1]
            stack.enter_context(patch.dict(os.environ, {"FAKE_PORT": str(port)}))

        def ssh(stack):
            # The check's connection answered, but ssh itself could not resolve the name.
            stack.enter_context(patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}))

        return [("unresolved", unresolved, "fake cannot be reached: ssh: Could not resolve hostname fake.invalid"),
                ("silent", silent, "fake cannot be reached: nothing answered on port"),
                ("ssh", ssh, "fake cannot be reached: ssh: Could not resolve hostname fake")]

    def test_a_farm_mac_that_cannot_be_reached_runs_the_lane_here_and_its_receipt_says_why(self):
        local = self.project / ".build/queuekeeper/gate"
        for name, take_offline, said in self.offline():
            with self.subTest(name), contextlib.ExitStack() as stack:
                shutil.rmtree(local, ignore_errors=True)
                take_offline(stack)
                started = time.monotonic()
                status, output, error = self.run_here("gate")
                self.assertEqual(status, 0, output + error)
                # One line says why, and the check took seconds, not ConnectTimeout for each address.
                lines = [line for line in error.splitlines() if line.startswith("queuekeeper: running gate on this Mac: ")]
                self.assertEqual(len(lines), 1, error)
                self.assertIn(said, lines[0])
                self.assertNotIn("not run", error)
                # Stretched by load: that each address has REACH_TIMEOUT, not ConnectTimeout, is proven exactly in
                # test_the_check_before_a_dispatch_tells_an_offline_farm_mac_from_a_misconfigured_one.
                self.assertLess(time.monotonic() - started, stretched(60))
                self.assertIn(f"Ran 2 tests in {self.project.resolve()}", (local / "run.log").read_text())
                receipt = json.loads((local / "source.json").read_text())
                self.assertEqual(receipt["ranOn"], "this Mac")
                self.assertIn(said, receipt["hereBecause"])
                # Nothing was sent.
                self.assertFalse((self.home / remote.ROOT / "checkouts").exists())
        # The negative control: reached, it goes there.
        self.assertEqual(self.run_here("gate")[0], 0)
        self.assertTrue((self.home / remote.ROOT / "checkouts").exists())

    LOST = remote.NoLocalNetwork("fake cannot be reached: 10.0.0.89: No route to host; macOS holds itself responsible "
                                 "for this process (PID 7), a Python with no app of its own", remote.LOST_FIX)
    AWAY = remote.Unreachable("fake cannot be reached: 10.0.0.89: No route to host", "wake it")

    def test_a_queue_gate_that_lost_the_local_network_runs_nothing_on_either_mac(self):
        """historical issue 300: the lane of a gate whose worker lost access since its last round."""
        with patch.dict(os.environ, {remote.QUEUE_GATE: "1"}), patch.object(remote, "reachable", side_effect=self.LOST):
            status, output, error = self.run_here("gate")
            self.assertNotIn(remote.QUEUE_GATE, os.environ)
        self.assertEqual(status, remote.LOST_ACCESS, output + error)
        self.assertIn("queuekeeper: gate not run, here or there: " + self.LOST.problem, error)
        self.assertNotIn("running gate on this Mac", error)
        for place in (".build/queuekeeper/gate", ".build/queuekeeper/remote/gate"):
            self.assertFalse((self.project / place).exists(), place)
        self.assertFalse((self.home / remote.ROOT / "checkouts").exists())

    def test_a_lost_local_network_or_an_away_farm_mac_otherwise_keeps_the_fallback(self):
        """The negative controls of historical issue 300: a queue gate whose other Mac is only away, and a session's
        own qk run, which has its session's access and so is not stopped by what its reach check says."""
        local = self.project / ".build/queuekeeper/gate"
        for name, environment, reason in (("away in a gate", {remote.QUEUE_GATE: "1"}, self.AWAY),
                                          ("lost, in no gate", {}, self.LOST), ("away, in no gate", {}, self.AWAY)):
            with self.subTest(name), patch.dict(os.environ, environment), \
                    patch.object(remote, "reachable", side_effect=reason):
                shutil.rmtree(local, ignore_errors=True)
                status, output, error = self.run_here("gate")
                self.assertEqual(status, 0, output + error)
                self.assertIn("queuekeeper: running gate on this Mac: " + reason.problem, error)
                self.assertIn(f"Ran 2 tests in {self.project.resolve()}", (local / "run.log").read_text())
                self.assertEqual(json.loads((local / "source.json").read_text())["hereBecause"], reason.problem)

    def test_a_lane_that_stays_here_in_a_queue_gate_does_not_pass_the_gate_on(self):
        """What a lane run here starts is no queue worker's own qk run, and keeps its fallback."""
        with patch.dict(os.environ, {remote.QUEUE_GATE: "1"}):
            status, output, error = self.run_here("own")
            self.assertEqual(status, 0, output + error)
            self.assertNotIn(remote.QUEUE_GATE, os.environ)

    def test_a_farm_mac_that_goes_offline_after_the_check_runs_the_lane_here_while_nothing_was_sent(self):
        # ssh fails at the connection that prepares another Mac, before anything is sent.
        with patch.object(remote, "reachable"), patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}):
            status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertIn("queuekeeper: running gate on this Mac: fake cannot be reached: ssh: Could not resolve hostname fake", error)
        self.assertIn(f"Ran 2 tests in {self.project.resolve()}",
                      (self.project / ".build/queuekeeper/gate/run.log").read_text())

    def test_a_run_whose_connection_is_lost_after_it_was_sent_is_unmeasured_and_never_runs_here(self):
        marker = self.checkout(0) / ".build/slow.pid"
        lane = runner = None
        try:
            with self.dropping(marker, FAKE_NO_RECONNECT="1"), patch.object(remote, "detached_seconds", return_value=1), \
                    patch.object(remote, "REATTACH_PAUSE", 0.1), patch.object(remote, "REATTACH_GRACE", 1):
                status, output, error = self.run_here("slow")
            lane = int(marker.read_text())
            runner = self.runner()
            self.assertEqual(status, lane_results.UNMEASURED, output + error)
            self.assertIn("queuekeeper: No result from fake (ssh exited 255: Timeout, server fake not responding.)", error)
            self.assertIn("The run is unmeasured", error)
            self.assertNotIn("running slow on this Mac", error)
            self.assertFalse((self.project / ".build/queuekeeper/slow").exists())
            # Nobody attends it, so another Mac stopped the run at its bound.
            self.all_ended(lane, runner)
        finally:
            for pid in (lane, runner):
                if pid is not None:
                    with contextlib.suppress(ProcessLookupError): os.kill(pid, signal.SIGKILL)

    def test_the_check_before_a_dispatch_tells_an_offline_farm_mac_from_a_misconfigured_one(self):
        reached = {"hostname": "fake.local", "port": 22, "addressFamily": "any",
                   "addresses": [{"address": "192.0.2.7", "seconds": 0.004, "outcome": "connected"}]}
        silent = {**reached, "addresses": [{"address": "fe80::1%en0", "seconds": 3.0, "outcome": "no answer in 3 s"},
                                           {"address": "192.0.2.7", "seconds": 0.001, "outcome": "Connection refused"}]}
        done = lambda status, said="": subprocess.CompletedProcess([], status, "", said)
        cases = [
            ({**reached, "addresses": None, "unresolved": "[Errno 8] nodename nor servname provided"}, None,
             remote.Unreachable, "Could not resolve hostname fake.local: [Errno 8]"),
            (silent, None, remote.Unreachable, "nothing answered on port 22 of fake.local (fe80::1%en0: no answer in 3 s; "
                                               "192.0.2.7: Connection refused)"),
            (reached, done(255, "ssh: connect to host fake.local port 22: Operation timed out\n"), remote.Unreachable,
             "Operation timed out"),
            (reached, subprocess.TimeoutExpired(["ssh"], remote.REACH_SECONDS), remote.Unreachable,
             f"`ssh fake true` did not finish in {remote.REACH_SECONDS}s"),
            (reached, done(255, "someone@fake.local: Permission denied (publickey).\n"), remote.Misconfigured,
             "ssh reached fake but could not log in: someone@fake.local: Permission denied"),
            (reached, done(255, "Host key verification failed.\n"), remote.Misconfigured, "could not log in"),
            (reached, done(1, "zsh: no such file or directory: /opt/homebrew/bin/brew\n"), remote.Misconfigured,
             "fake's login shell could not run `true` (exit 1)"),
            # A host reached through a proxy is checked by ssh alone.
            ({"hostname": "fake.local", "port": 22, "addressFamily": "any", "unchecked": "through a proxy"}, done(0),
             None, None),
            (reached, done(0), None, None)]
        for found, checked, kind, said in cases:
            with self.subTest(found=found, checked=checked), \
                    patch.object(remote, "connection", return_value=found) as measured, \
                    patch.object(remote, "ssh", side_effect=[checked]) as ssh:
                if kind is None:
                    remote.reachable("fake")
                else:
                    with self.assertRaises(kind) as raised:
                        remote.reachable("fake")
                    self.assertIn(said, str(raised.exception))
                    # A misconfiguration is never taken for an offline Mac, nor the reverse.
                    self.assertEqual(isinstance(raised.exception, remote.Misconfigured), kind is remote.Misconfigured)
            # Each address has REACH_TIMEOUT, and ssh REACH_SECONDS, not ConnectTimeout for each address.
            self.assertEqual(measured.call_args.args, ("fake", remote.REACH_TIMEOUT))
            if ssh.called: self.assertEqual(ssh.call_args.kwargs["timeout"], remote.REACH_SECONDS)
        # After the work was sent, only a line that says ssh never connected is an offline Mac.
        self.assertIsInstance(remote.ssh_failure("fake", "Timeout, server fake not responding.", sent=True),
                              remote.Misconfigured)
        self.assertIsInstance(remote.ssh_failure("fake", "Timeout, server fake not responding."), remote.Unreachable)
        self.assertIsInstance(remote.ssh_failure("fake", "ssh: connect to host fake port 22: No route to host",
                                                 sent=True), remote.Unreachable)

    def test_a_process_denied_the_local_network_says_so_not_that_the_farm_mac_is_away(self):
        """historical issue 282: a worker whose session ended got No route to host from another Mac that others
        reached; its check says its own process lost Local Network access, and searches for no rename."""
        refused = {"hostname": "fake.local", "port": 22, "addressFamily": "any",
                   "addresses": [{"address": "10.0.0.89", "seconds": 0.001, "outcome": "No route to host"}]}
        lost = "macOS holds itself responsible for this process (PID 7), a Python with no app of its own"
        for said, kind in ((lost, remote.NoLocalNetwork), (None, remote.Unreachable)):
            with self.subTest(lost=said), patch.object(remote, "connection", return_value=refused), \
                    patch.object(remote, "local_network_lost", return_value=said), \
                    patch.object(remote, "rediscover", return_value=None) as searched:
                with self.assertRaises(remote.Unreachable) as raised:
                    remote.reachable("fake")
                self.assertIs(type(raised.exception), kind)
                self.assertIn("10.0.0.89: No route to host", raised.exception.problem)
                self.assertEqual(lost in raised.exception.problem, said is not None)
                self.assertEqual(searched.called, said is None)
        # A refused login is a configuration problem whatever the process's access.
        with patch.object(remote, "connection", return_value={**refused, "addresses": [
                    {"address": "10.0.0.89", "seconds": 0.001, "outcome": "connected"}]}), \
                patch.object(remote, "ssh", return_value=subprocess.CompletedProcess([], 255, "", "x: Permission denied (publickey).\n")), \
                patch.object(remote, "local_network_lost", return_value=lost) as asked:
            with self.assertRaises(remote.Misconfigured): remote.reachable("fake")
            asked.assert_not_called()

    def test_local_network_loss_is_read_from_the_process_macos_holds_responsible(self):
        python = "/opt/homebrew/Cellar/python@3.14/3.14.6/Frameworks/Python.framework/Versions/3.14/Resources/Python.app/Contents/MacOS/Python"
        claude = "/Users/someone/Library/Application Support/Claude/claude-code/2.1.317/x/claude.app/Contents/MacOS/claude"
        cases = [((41, python), "macOS holds itself responsible for this process (PID 41)"),
                 ((40, "/opt/homebrew/bin/python3.14"), "macOS holds PID 40, /opt/homebrew/bin/python3.14, responsible"),
                 ((40, "/usr/bin/python3"), "macOS holds PID 40, /usr/bin/python3, responsible"),
                 ((40, claude), None), ((40, "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal"), None),
                 ((40, "/usr/local/bin/pythonista-helper"), None), ((40, ""), None), (None, None)]
        for found, said in cases:
            with self.subTest(found=found), patch.object(remote, "responsible_for", return_value=found):
                lost = remote.local_network_lost(41)
                if said is None: self.assertIsNone(lost)
                else: self.assertIn(said, lost)

    def test_a_recorded_answer_stands_in_for_macos_in_every_queuekeeper_a_test_starts(self):
        """vocaro/queuekeeper#220: the suite's own process is kept from asking macOS (host_isolation), and so is each
        queuekeeper it starts, by remote.RESPONSIBLE. Run by a queue worker a Python is held responsible for, a lane
        a test offered to a Mac that is not there read that it had lost the local network, and the test failed."""
        self.assertEqual(os.environ[remote.RESPONSIBLE], "unsaid")
        self.assertIn(remote.RESPONSIBLE, host_isolation.ISOLATION)
        python = "/opt/homebrew/bin/python3.14"
        asked = "import json, os; from queuekeeper import remote; " \
                "print(json.dumps([remote.responsible_for(os.getpid()), remote.local_network_lost()]))"
        def child(recorded):
            ran = subprocess.run([sys.executable, "-c", asked], capture_output=True, text=True, timeout=stretched(60),
                                 env={**os.environ, "PYTHONPATH": host_isolation.pythonpath(), remote.RESPONSIBLE: recorded})
            self.assertEqual(ran.returncode, 0, ran.stderr)
            return json.loads(ran.stdout)
        # As the suite sets it, and as any text that names no process: macOS does not say, so nothing is lost.
        for unsaid in ("unsaid", "", "0 /usr/bin/python3", "-4 x"):
            self.assertEqual(child(unsaid), [None, None], unsaid)
        # A recorded process is the answer, and a Python among them reads as the local network lost.
        found, lost = child(f"41 {python}")
        self.assertEqual(found, [41, python])
        self.assertIn(f"macOS holds PID 41, {python}, responsible for this process", lost)
        self.assertEqual(child("41 /Applications/Claude.app/Contents/MacOS/Claude"),
                         [[41, "/Applications/Claude.app/Contents/MacOS/Claude"], None])
        # In this process the call itself answers so, once host_isolation's stand-in is out of the way.
        with patch.object(remote, "responsible_for", host_isolation.ASKED_OF_MACOS):
            self.assertIsNone(remote.responsible_for(os.getpid()))
            with patch.dict(os.environ, {remote.RESPONSIBLE: f"7 {python}"}):
                self.assertEqual(remote.responsible_for(os.getpid()), (7, python))

    @unittest.skipUnless(sys.platform == "darwin", "macOS's responsibility")
    def test_macos_names_a_live_process_and_its_executable_as_responsible(self):
        """Against the real call: this process's responsible process is alive and has an executable, and a child
        started detached, as Queue.start starts a worker, has the same one while this process's app runs."""
        found = host_isolation.RESPONSIBLE_FOR(os.getpid())
        self.assertIsNotNone(found)
        held, path = found
        # Alive, though it may be another user's, such as sshd's on another Mac, which a signal may not reach
        # (historical issue 296).
        try: os.kill(held, 0)
        except PermissionError: pass
        self.assertTrue(Path(path).is_file(), path)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        try: self.assertEqual(host_isolation.RESPONSIBLE_FOR(child.pid)[0], held if held != os.getpid() else child.pid)
        finally:
            child.kill()
            child.wait()

    def misconfigurations(self):
        """Each configuration problem of another Mac's that stops a lane, as a function that
        brings it about in an ExitStack, with what queuekeeper says of it."""
        def login(stack):
            stack.enter_context(patch.dict(os.environ, {"FAKE_DENIED": "1"}))

        def xcode(stack):
            # Another Mac has another toolchain than a plugin asks it to match.
            stack.enter_context(patch.object(plugins, "DISPATCH_MATCH", [lambda location: self.toolchain_match()]))

        def toolkit(stack):
            # Another Mac's login shell has no python3 to run the toolkit.
            python = self.tools / "python3"
            target = os.readlink(python)
            python.unlink()
            python.write_text('#!/bin/sh\necho "zsh:1: command not found: python3" >&2\nexit 127\n')
            host_isolation.executable(python)
            stack.callback(lambda: (python.unlink(), python.symlink_to(target)))

        def provisioning(stack):
            # Another Mac lacks what provisioning needs, and this Mac, which provisions before a lane here too
            # (vocaro/queuekeeper#19), has it.
            settings = json.loads((self.project / "queuekeeper.json").read_text())
            settings["lanes"]["provision"]["command"] = [
                sys.executable, "-c", f"import os; raise SystemExit(4 if os.environ.get({remote.DISPATCHER!r}) else 0)"]
            (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
            commit_all(self.project)

        return [("login", login, ["ssh reached fake but could not log in: someone@fake: Permission denied",
                                  "authorized_keys, until `ssh fake true` succeeds"]),
                ("xcode", xcode,["fake refused it: the Xcode at", "not the dispatcher's Xcode 99.0 Build version 99A1",
                                  "install this Mac's Xcode at that path on another Mac"]),
                ("toolkit", toolkit, ["fake could not run the toolkit", "command not found: python3",
                                      "qk remote setup"]),
                ("provisioning", provisioning, ["fake could not provision its checkout: the provision lane exited 4",
                                                "what provisioning needs"])]

    def test_a_misconfigured_farm_mac_stops_the_lane_until_here_runs_it_on_this_mac(self):
        local = self.project / ".build/queuekeeper/gate"
        for name, misconfigure, said in self.misconfigurations():
            with self.subTest(name), contextlib.ExitStack() as stack:
                shutil.rmtree(local, ignore_errors=True)
                misconfigure(stack)
                status, output, error = self.run_here("gate")
                # A configuration problem waits for the owner's decision: nothing runs here.
                self.assertFalse(local.exists(), f"{name} ran the lane here:\n{error}")
                self.assertEqual(status, remote.MISCONFIGURED, output + error)
                for text in ["queuekeeper: gate not run: ", *said, "queuekeeper: to fix it, ", "the owner's decision",
                             "`qk run --here gate`"]:
                    self.assertIn(text, error)
                self.assertNotIn("running gate on this Mac", error)
                status, output, error = self.run_here("--here", "gate")
                self.assertEqual(status, 0, output + error)
                self.assertIn(f"Ran 2 tests in {self.project.resolve()}", (local / "run.log").read_text())

    def racing_git(self):
        """Put a stand-in for git first on PATH. With FAKE_PUSH set, a push to a repository whose path holds
        FAKE_PUSH_ONLY (any, unset) fails as one that loses the race for the commit's ref to another session's
        push of the same commit does, after the winner's push lands the ref (race); after that and the winner's
        dispatch placing the commit, which deletes the ref, before it names the commit as a checkout's (placed),
        and once it has (cached); or with the ref naming another commit (other). With fail it lands nothing, and with full it
        fails as a full disk does. FAKE_PUSH_RACES (1) of the pushes do so; the later ones are git's own."""
        real = shutil.which("git")
        wrapper = self.tools / "git"
        wrapper.write_text(f"""#!/bin/sh
if [ "$3" = push ] && [ -n "$FAKE_PUSH" ]; then
    for word; do target=$refspec; refspec=$word; done
    case "$target" in *"${{FAKE_PUSH_ONLY:-}}"*) ;; *) exec {shlex.quote(real)} "$@" ;; esac
    bare="$FAKE_HOME/${{target#*:}}" commit="${{refspec%%:*}}" ref="${{refspec#*:}}"
    count="$bare.races"
    races=$(cat "$count" 2>/dev/null || echo 0)
    [ "$races" -lt "${{FAKE_PUSH_RACES:-1}}" ] || exec {shlex.quote(real)} "$@"
    echo $((races + 1)) > "$count"
    case "$FAKE_PUSH" in
    fail) ;;
    full) echo "error: unpack failed: unpack-objects abnormal exit: No space left on device" >&2; exit 1 ;;
    *) {shlex.quote(real)} "$@" || exit ;;
    esac
    case "$FAKE_PUSH" in
    placed|cached) {shlex.quote(real)} --git-dir "$bare" update-ref -d "$ref"
        {shlex.quote(real)} --git-dir "$bare" update-ref -d "refs/queuekeeper/checkouts/$commit" ;;
    other) {shlex.quote(real)} --git-dir "$bare" update-ref "$ref" "$commit^" ;;
    esac
    [ "$FAKE_PUSH" = cached ] && {shlex.quote(real)} --git-dir "$bare" update-ref "refs/queuekeeper/checkouts/$commit" "$commit"
    echo "error: cannot lock ref '$ref': reference already exists" >&2
    exit 1
fi
exec {shlex.quote(real)} "$@"
""")
        host_isolation.executable(wrapper)

    def raced(self, mode, *, races=1, only="", pushes=None):
        """qk run gate with racing_git's mode, from a new commit, so that each race starts afresh."""
        for count in (self.home / remote.ROOT / "repositories").glob("*.races"): count.unlink()
        (self.project / "README.md").write_text(f"{mode} {races} {only} {pushes}\n")
        commit = commit_all(self.project)
        variables = {"FAKE_PUSH": mode, "FAKE_PUSH_RACES": str(races), "FAKE_PUSH_ONLY": only}
        with patch.dict(os.environ, variables), patch.object(remote, "RACE_PAUSE", 0.01), \
                patch.object(remote, "RACE_PUSHES", pushes or remote.RACE_PUSHES):
            status, output, error = self.run_here("gate")
        return commit, status, output + error

    def test_a_push_that_loses_the_race_for_a_ref_the_farm_mac_holds_has_sent_the_commit(self):
        self.racing_git()
        self.qk("remote", "run", "gate")  # the repositories there, and a commit with a parent there
        ran = self.project / ".build/queuekeeper/remote/gate"
        for mode, only in [("race", ""), ("cached", ""), ("placed", ""), ("placed", "example-project.git")]:
            with self.subTest(mode=mode, only=only):
                commit, status, said = self.raced(mode, only=only)
                self.assertEqual(status, 0, said)
                self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), commit)
                self.assertIn(f"Ran 2 tests in {self.checkout(0).resolve()}", (ran / "run.log").read_text())
                sends = json.loads((ran / "source.json").read_text())["preparation"]["sends"]
                raced = [sent for sent in sends if only in sent["repository"]]
                # The ref gone with neither ref naming the commit, it is pushed again, and that push lands it.
                again = mode == "placed"
                self.assertEqual("pushing it again" in said, again, said)
                self.assertEqual("all the same: another session's push of the commit took its ref first" in said,
                                 not again, said)
                for sent in raced:
                    self.assertEqual(sent.get("attempts"), 2 if again else None, sent)
                    self.assertEqual("race" in sent, not again, sent)
                    if again:
                        self.assertEqual(sent["status"], 0)
                        self.assertTrue(any("reference already exists" in line for line in sent["raced"][0]), sent)
        # The regression, historical issue 152: with one push, as before, the toolkit's commit placed by the
        # winning dispatch stopped the lane with exit 78, advising a repair.
        commit, status, said = self.raced("placed", only="example-project.git", pushes=1)
        self.assertEqual(status, remote.MISCONFIGURED, said)
        self.assertIn("lost the race for the commit's ref", said)
        # Each push losing the race and landing nothing names the race, not a repair, and nothing runs.
        local = self.project / ".build/queuekeeper/gate"
        commit, status, said = self.raced("fail", races=remote.RACE_PUSHES)
        self.assertEqual(status, remote.MISCONFIGURED, said)
        self.assertIn(f"fake did not receive {commit[:12]} into ~/", said)
        self.assertIn(f"each of its {remote.RACE_PUSHES} pushes lost the race for the commit's ref", said)
        self.assertIn("`git ls-remote` listed neither ref", said)
        self.assertIn("start dispatches of one commit a few seconds apart; nothing on fake needs repair", said)
        self.assertNotIn("free space", said)
        self.assertEqual(said.count("pushing it again"), remote.RACE_PUSHES - 1, said)
        self.assertFalse(local.exists())
        # A ref that names another commit is no race won, and a failure that is no race is not pushed again.
        commit, status, said = self.raced("other")
        self.assertEqual(status, remote.MISCONFIGURED, said)
        self.assertIn(f"names {git(self.project, 'rev-parse', commit + '^')[:12]} instead", said)
        self.assertNotIn("pushing it again", said)
        commit, status, said = self.raced("full")
        self.assertEqual(status, remote.MISCONFIGURED, said)
        self.assertIn(f"fake did not receive {commit[:12]}", said)
        self.assertIn("No space left on device", said)
        self.assertIn("or free space there, until the push succeeds", said)
        self.assertNotIn("pushing it again", said)
        self.assertNotIn("lost the race", said)
        self.assertFalse(local.exists())

    def test_offload_only_passes_the_farm_macs_status_through_and_never_runs_the_lane_here(self):
        status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, 0, output + error)
        self.assertIn(f"Ran 2 tests in {self.checkout(0).resolve()}",
                      (self.project / ".build/queuekeeper/remote/gate/run.log").read_text())
        self.assertEqual(self.qk("remote", "passed", "gate")[0], 0)
        self.assertEqual(self.run_here("--offload-only", "failing")[0], 5)
        self.assertIn("Ran 2 tests", (self.project / ".build/queuekeeper/remote/failing/run.log").read_text())
        for lane in ["gate", "failing"]:
            self.assertFalse((self.project / ".build/queuekeeper" / lane).exists())

    def test_queue_offload_only_skips_an_unreachable_alias_and_dispatches_to_the_next(self):
        reach = remote.reachable
        away = remote.Unreachable("away is offline", "wake it")

        def reachable(host):
            if host == "away": raise away
            return reach(host)

        with farm_fixture.only("away", "fake"), patch.dict(os.environ, {remote.QUEUE_GATE: "1"}), \
                patch.object(remote, "reachable", side_effect=reachable) as asked:
            status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, 0, output + error)
        self.assertEqual([call.args[0] for call in asked.call_args_list[:2]], ["away", "fake"])
        receipt = json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
        self.assertEqual(receipt["host"], "fake")
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())

    def test_offload_only_exits_busy_when_the_farm_mac_declines_and_stops_when_it_is_misconfigured(self):
        with self.busy_farm_mac():
            status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("queuekeeper: gate not run: fake is busy: fake did not take it: its heavy-work queue cannot "
                      "take the lane now: ", error)
        # Why its queue declined, as another Mac's admission said it there: the dispatcher's log and admission line
        # name the cause, with no look at another Mac's own log (2026-11-12).
        self.assertIn("it waits behind exclusive work holding the host", error)
        self.assertFalse((self.checkout(0) / offload_host.DECLINED_NOTE).exists() and
                         git(self.checkout(0), "status", "--porcelain", "--", offload_host.DECLINED_NOTE))
        with farm_fixture.only():
            status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("queuekeeper: gate not run: the farm has no Mac that takes work now", error)
        # An offline Mac declines too, and the caller runs the lane here itself.
        with patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}):
            status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("queuekeeper: gate not run: fake cannot be reached", error)
        with patch.dict(os.environ, {"FAKE_DENIED": "1"}):
            status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertIn("ssh reached fake but could not log in", error)
        # Never here, and no result of another Mac's either.
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        self.assertFalse((self.project / ".build/queuekeeper/remote/gate").exists())
        # A toolkit checkout with changes no longer declines: it goes as a snapshot.
        (self.toolkit / "queuekeeper.json").write_text((self.toolkit / "queuekeeper.json").read_text() + "\n")
        status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, 0, output + error)
        self.assertTrue(json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
                        ["toolkitSnapshot"])
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        git(self.toolkit, "checkout", "--", "queuekeeper.json")
        shutil.rmtree(self.project / ".build/queuekeeper/remote/gate")
        # A lane another Mac never takes, and --here, contradict the mode.
        for lane, because in [("build", "the lane says: its goldens"), ("local-pair", "its lane build says"),
                              ("own", "a self lane runs where it starts")]:
            status, _output, error = self.run_here("--offload-only", lane)
            self.assertEqual(status, 2)
            self.assertIn(f"{lane} stays on this Mac ({because}", error)
        with self.assertRaises(SystemExit):
            self.run_here("--offload-only", "--here", "gate")

    def test_offload_wait_runs_the_lane_on_another_mac_waiting_there_and_never_here(self):
        """vocaro/queuekeeper#274: the stacked gate kept off this Mac waits in another Mac's queue, as a lane placed
        only there does, rather than having one try at it (--offload-only). Exit 75 when no Mac but the batch's can
        be sent it or reached, MISCONFIGURED when one is misconfigured, and never a run here."""
        status, output, error = self.run_here("--offload-wait", "gate")
        self.assertEqual(status, 0, output + error)
        self.assertIn("queuekeeper: gate runs only on fake (--offload-wait never runs it here)", error)
        self.assertEqual(json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())["ranOn"],
                         "fake")
        # Not as --if-free work: it waits for the Mac's admission there.
        self.assertEqual(self.run_here("--offload-wait", "failing")[0], 5)
        for lane in ["gate", "failing"]:
            self.assertFalse((self.project / ".build/queuekeeper" / lane).exists())
        # The batch's Mac, the farm's only other one, is left out: no verdict, which the queue tries again later.
        with patch.dict(os.environ, {remote.QUEUE_GATE_EXCLUDE: "fake"}):
            status, output, error = self.run_here("--offload-wait", "gate")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("queuekeeper: gate not run: --offload-wait never runs it here, and the farm has no Mac", error)
        with farm_fixture.only():
            self.assertEqual(self.run_here("--offload-wait", "gate")[0], resources.BUSY)
        with patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}):
            status, output, error = self.run_here("--offload-wait", "gate")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("queuekeeper: gate not run: fake cannot be reached", error)
        with patch.dict(os.environ, {"FAKE_DENIED": "1"}):
            status, output, error = self.run_here("--offload-wait", "gate")
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        # A lane another Mac never takes contradicts the mode, as it does --offload-only's; so does --here.
        status, _output, error = self.run_here("--offload-wait", "build")
        self.assertEqual(status, 2)
        self.assertIn("build stays on this Mac (the lane says: its goldens", error)
        self.assertIn("so --offload-wait cannot offer it", error)
        with self.assertRaises(SystemExit):
            self.run_here("--offload-wait", "--offload-only", "gate")

    def test_an_offload_wait_queues_on_a_busy_remote_mac_and_runs_after_admission(self):
        record = remote.lane_wait.path_of(self.project, "gate")
        log = Path(self.temp.name) / "offload-wait.log"
        command = [sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project),
                   "run", "--offload-wait", "gate"]
        dispatcher = None
        try:
            with self.busy_farm_mac(), log.open("w") as output:
                dispatcher = subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT,
                                              preexec_fn=host_isolation.default_signals)
                self.until(lambda: (remote.lane_wait.current(record) or {}).get("kind") == "admission",
                           "the remote admission wait was not reported")
                self.assertEqual(remote.lane_wait.current(record)["mac"], "fake")
                self.assertIsNone(dispatcher.poll(), log.read_text())
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), 0, log.read_text())
        finally:
            if dispatcher is not None and dispatcher.poll() is None:
                dispatcher.terminate()
                dispatcher.wait(timeout=stretched(60))
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        receipt = json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
        self.assertEqual(receipt["ranOn"], "fake")

    def test_a_screen_retry_keeps_the_chosen_macs_display_awake_only_while_waiting(self):
        # The worker learned the requirement on an earlier run. Neither checkout declares it.
        log = Path(self.temp.name) / "screen-retry.log"
        held = self.home / "assertion"
        host_isolation.executable(self.tools / "caffeinate",
            f'#!{sys.executable}\nimport pathlib, signal, sys\n'
            f'path = pathlib.Path({str(held)!r})\n'
            'def release(*args):\n'
            '    with path.open("a") as record: print("released", file=record)\n'
            '    sys.exit(0)\n'
            'signal.signal(signal.SIGTERM, release)\nsignal.alarm(120)\n'
            'with path.open("a") as record: print(*sys.argv[1:], file=record)\n'
            'signal.pause()\n')
        command = [sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project),
                   "run", "--offload-wait", "--unlocked-screen", "suites"]
        dispatcher = None
        try:
            # Provision can start. The whole-host gate needs the remaining slot too.
            with self.busy_mac(kind=None), log.open("w") as output:
                dispatcher = subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT,
                                              env={**os.environ, remote.QUEUE_GATE: "1"},
                                              preexec_fn=host_isolation.default_signals)
                self.until(lambda: (held.exists() and held.read_text()) or dispatcher.poll() is not None,
                           "no waiting assertion")
                self.assertIsNone(dispatcher.poll(), log.read_text())
                self.assertRegex(held.read_text(), r"^-d -w \d+\n$")
            self.assertEqual(dispatcher.wait(timeout=stretched(120)), 0, log.read_text())
        finally:
            if dispatcher is not None and dispatcher.poll() is None:
                dispatcher.terminate()
                dispatcher.wait(timeout=stretched(60))
        self.assertEqual(held.read_text().splitlines()[1:], ["released"])
        receipt = self.slot_receipt("suites")["result"]["receipt"]
        self.assertEqual(receipt["screen"]["state"], "unlocked")

    def paired_gate(self, companion, release):
        return patch.dict(os.environ, {remote.QUEUE_GATE: "1", remote.QUEUE_GATE_EXCLUDE: companion,
                                       remote.QUEUE_GATE_RELEASE: str(release)})

    def test_a_bisect_uses_the_third_mac_when_local_admission_is_busy(self):
        homes = durable_scratch()
        self.addCleanup(homes.cleanup)
        root = Path(homes.name)
        (root / "mini").mkdir()
        (root / "mini.tmp").mkdir()
        released = self.project.parent / "older-finished"
        with farm_fixture.only("fake", "mini"), patch.dict(os.environ, {
                "FAKE_HOMES": str(root), "FAKE_ALIASES": "mini"}), self.busy_here(), \
                self.paired_gate("fake", released), patch.object(remote, "execute", wraps=remote.execute) as offered:
            status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertFalse(released.exists())
        offered.assert_called_once()
        receipt = json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
        self.assertEqual((receipt["ranOn"], receipt["farmMac"]), ("mini", "mini"))
        self.assertFalse((self.checkout(0) / ".build/queuekeeper/gate/source.json").exists())
        self.assertFalse((self.project / ".build/queuekeeper/gate/source.json").exists())

    def test_paired_bisect_and_isolation_stack_use_three_macs_and_release_admission(self):
        homes = durable_scratch()
        self.addCleanup(homes.cleanup)
        root = Path(homes.name)
        mini = root / "mini"
        mini.mkdir()
        (root / "mini.tmp").mkdir()
        (root / "mini.busy-limit").write_text("2000")
        (root / "fake.busy-limit").write_text("3000")
        release = root / "release"
        starts = {role: root / role for role in ("older", "newer", "later")}
        script = (
            "import json, os, time\n"
            "from pathlib import Path\n"
            "if Path('older').exists() and Path('newer').exists() and not Path('later').exists():\n"
            "    print('Ran 1 tests')\n"
            "    raise SystemExit(1)\n"
            "role = next(role for role in ('later', 'older', 'newer') if Path(role).exists())\n"
            f"root = Path({str(root)!r})\n"
            "start = root / role\n"
            "if not start.exists():\n"
            "    temporary = start.with_suffix('.starting')\n"
            "    temporary.write_text(json.dumps([os.environ['HEAVY_SLOT_DIR'], os.getpid()]))\n"
            "    temporary.rename(start)\n"
            f"    deadline = time.monotonic() + {stretched(75)}\n"
            "    while not (root / 'release').exists() and time.monotonic() < deadline:\n"
            "        time.sleep(0.05)\n"
            "print('Ran 1 tests')\n"
            "raise SystemExit(1 if role == 'older' else 0)\n"
        )
        config_file = self.project / "queuekeeper.json"
        settings = {"schemaVersion": 1, "name": "Example", "lanes": {
            "gate": {"command": [sys.executable, "-c", script], "resource": "heavy", "wholeHost": True,
                     "minimumTests": 1, "timeout": int(stretched(90))}}}
        config_file.write_text(json.dumps(settings))
        base = commit_all(self.project)
        git(self.project, "branch", "-M", "main")
        git(self.project, "config", "user.name", "Test")
        git(self.project, "config", "user.email", "test@example.com")
        origin = self.project.parent / "origin.git"
        git(self.project, "clone", "-q", "--bare", ".", str(origin))
        git(self.project, "remote", "add", "origin", str(origin))
        for role in starts:
            git(self.project, "switch", "-q", "-c", role, base)
            (self.project / role).touch()
            commit_all(self.project)
        git(self.project, "switch", "-q", "main")

        readers = {"here": offload_host.admissions_now, "fake": lambda: remote.admissions_there("fake"),
                   "mini": lambda: remote.admissions_there("mini")}
        farm_fixture.write("fake", "mini")
        with patch.dict(os.environ, {"FAKE_HOMES": str(root), "FAKE_ALIASES": "mini",
                                     "QUEUEKEEPER_ROOT": str(self.toolkit)}), \
                patch.object(merge_queue.Queue, "start"), patch.object(merge_queue, "STACK_POLL", 0.1), \
                contextlib.redirect_stdout(StringIO()) as queue_log:
            entries = [merge_queue.add(self.project, role) for role in ("older", "newer")]
            queue = merge_queue.Queue(self.project)
            worker = merge_queue.Worker(queue)
            self.assertTrue(worker.round(), queue_log.getvalue())
            self.assertEqual((worker.limit, worker.suspects), (1, 2), queue_log.getvalue())
            entries.append(merge_queue.add(self.project, "later"))
            observations, gate_processes, locations = {}, {}, set()
            failures = []

            def measure():
                try:
                    self.until(lambda: all(path.exists() for path in starts.values()),
                               "the two halves and their isolation stack did not all start")
                    for path in starts.values():
                        directory, pid = json.loads(path.read_text())
                        locations.add(directory)
                        gate_processes[pid] = None
                    gate_processes.update(offload_host.census(gate_processes) or {})
                    observations.update((host, read()) for host, read in readers.items())
                except Exception as error:
                    failures.append(error)
                finally:
                    release.touch()

            watcher = threading.Thread(target=measure, daemon=True)
            watcher.start()
            try:
                self.assertTrue(worker.round(), queue_log.getvalue())
            finally:
                watcher.join(timeout=stretched(80))
                release.touch()
                worker.drop_stacked("the synthetic exercise ended")
            self.assertFalse(watcher.is_alive(), queue_log.getvalue())
            if failures:
                raise AssertionError(queue_log.getvalue()) from failures[0]
            self.assertEqual(locations,
                             {os.environ["HEAVY_SLOT_DIR"], os.environ["FAKE_SLOTS"], str(root / "mini.slots")},
                             queue_log.getvalue())
            self.assertEqual(len(gate_processes), 3)
            self.assertTrue(all(gate_processes.values()), "all three lanes must still be running during the overlap")
            for host, reading in observations.items():
                with self.subTest(host=host):
                    self.assertEqual(reading["state"], "observed", reading["reasons"])
                    self.assertEqual([holder["process"] for holder in reading["holders"]], ["running"])
            self.assertTrue(worker.round(), queue_log.getvalue())
            self.assertEqual([queue.read(entry)["state"] for entry in entries],
                             [merge_queue.FAILED, merge_queue.LANDED, merge_queue.LANDED], queue_log.getvalue())
            self.assertEqual(offload_host.census(gate_processes), {}, "no measured gate process should remain")
            for host, read in readers.items():
                with self.subTest(after=host):
                    reading = read()
                    self.assertEqual((reading["state"], reading["holders"], reading["waiters"]),
                                     ("observed", [], []), reading["reasons"])

    def test_a_bisect_hands_off_to_this_mac_only_after_the_remote_refuses_admission(self):
        released = self.project.parent / "older-finished"
        real_execute, capacity = remote.execute, remote.capacity_there

        def send(*args, **kwargs):
            self.assertFalse(released.exists())
            try:
                return real_execute(*args, **kwargs)
            except remote.Busy as error:
                self.assertIn("its heavy-work queue cannot take the lane now:", str(error))
                released.touch()
                raise

        # Let a stale room reading send an offer to a genuinely full host. This Mac stays ineligible
        # until the older half finishes, while the remote command never passes admission.
        roomy = {"slots": 3, "slotsMax": 3, "busy": [], "cpuBusy": 1, "busyLimit": 90, "memory": 1}
        with self.busy_farm_mac(), self.paired_gate(remote.HERE, released), \
                patch.object(remote, "FREE_WAIT", 0.1), patch.object(remote, "execute", side_effect=send) as offered, \
                patch.object(remote, "capacity_there", side_effect=lambda host, **kw:
                             capacity(host, **kw) if released.exists() else roomy):
            status, output, error = self.run_here("--offload-wait", "gate")
        self.assertEqual(status, 0, output + error)
        self.assertTrue(released.exists())
        offered.assert_called_once()
        self.assertEqual(self.ran_here()["ranOn"], "this Mac")
        self.assertFalse((self.checkout(0) / ".build/queuekeeper/gate/source.json").exists())

    def test_a_bisect_hands_off_to_the_released_remote_mac_after_local_admission_waits(self):
        released = self.project.parent / "older-finished"
        actual = resources.Admission.__enter__

        def contend(admission):
            try: return actual(admission)
            except TimeoutError:
                released.touch()
                raise

        with self.busy_here(), self.paired_gate("fake", released), patch.object(remote, "FREE_WAIT", 0.1), \
                patch.object(resources.Admission, "__enter__", contend):
            status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertTrue(released.exists())
        receipt = json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
        self.assertEqual(receipt["ranOn"], "fake")
        self.assertFalse((self.project / ".build/queuekeeper/gate/source.json").exists())

    def test_a_bisect_keeps_an_admitted_remote_result_even_when_the_work_exits_busy(self):
        released = self.project.parent / "older-finished"
        config_path = self.project / "queuekeeper.json"
        settings = json.loads(config_path.read_text())
        settings["lanes"]["gate"]["command"] = [sys.executable, "-c",
            f"import pathlib; pathlib.Path({str(released)!r}).touch(); print('Ran 2 tests'); raise SystemExit(75)"]
        config_path.write_text(json.dumps(settings))
        commit_all(self.project)
        take = remote.Frames.take
        def without_wait_updates(receiver, frame):
            if not frame.startswith(b"W "): return take(receiver, frame)

        with self.paired_gate(remote.HERE, released), patch.object(remote.Frames, "take", without_wait_updates), \
                patch.object(remote, "execute", wraps=remote.execute) as offered:
            status, output, error = self.run_here("--offload-wait", "gate")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertTrue(released.exists())
        offered.assert_called_once()
        receipt = json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
        self.assertEqual(receipt["result"]["exitStatus"], resources.BUSY)
        self.assertNotIn("notStarted", receipt["result"])
        self.assertFalse((self.project / ".build/queuekeeper/gate/source.json").exists())

    def test_a_bisect_requires_the_current_offer_id_in_a_busy_receipt(self):
        initial = set(self.records())
        def remove_fixture_records():
            for path in set(self.records()) - initial: path.unlink()
        self.addCleanup(remove_fixture_records)
        released = self.project.parent / "older-finished"
        take = remote.Frames.take
        roomy = {"slots": 3, "slotsMax": 3, "busy": [], "cpuBusy": 1, "busyLimit": 90, "memory": 1}

        for identifier in (None, "another-dispatch"):
            with self.subTest(identifier=identifier):
                released.unlink(missing_ok=True)
                altered = []
                def reply(receiver, frame):
                    if frame.startswith(b"R "):
                        result = json.loads(frame[2:])
                        self.assertTrue(result["notStarted"], result)
                        if identifier is None: result.pop("notStarted")
                        else: result["notStarted"] = identifier
                        altered.append(result)
                        released.touch()
                        frame = b"R " + json.dumps(result).encode() + b"\n"
                    return take(receiver, frame)
                with self.busy_farm_mac(), self.paired_gate(remote.HERE, released), \
                        patch.object(remote, "capacity_there", return_value=roomy), \
                        patch.object(remote.Frames, "take", reply), \
                        patch.object(remote, "execute", wraps=remote.execute) as offered:
                    status, output, error = self.run_here("--offload-wait", "gate")
                self.assertEqual(status, lane_results.UNMEASURED, output + error)
                self.assertEqual(len(altered), 1)
                offered.assert_called_once()
                self.assertFalse((self.project / ".build/queuekeeper/gate/source.json").exists())

    def test_a_bisect_keeps_its_admission_identity_and_deadline_at_handoff(self):
        released = self.project.parent / "older-finished"
        settings = {"lanes": {"gate": {}}}
        offered = remote.lane_offer(self.project, settings, "gate", [], None, True, True, None, ("fake",),
                                    strict=True)
        offered.choosing = True
        place = resources.Place()
        offered.place, offered.label = place, "gate"
        began, attempts = 100, []
        clock = [began]
        admitted = object()

        def busy(**_options):
            attempts.append((offered.choosing, offered.place.identity, offered.deadline))
            raise remote.Busy("another Mac declined")

        def release(seconds):
            clock[0] += seconds
            released.touch()

        def admit(seconds):
            self.assertEqual(seconds, 3)
            return admitted

        with patch.object(offered, "attempt", side_effect=busy), \
                patch.object(remote.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(remote.time, "sleep", side_effect=release), patch.object(remote, "FREE_WAIT", 5), \
                contextlib.redirect_stderr(StringIO()):
            result = remote.wait_beside(offered, admit, 8, remote.HERE, released)
        self.assertIs(result, admitted)
        self.assertEqual(attempts, [(False, place.identity, began + 8), (True, place.identity, began + 8)])

    def test_an_expired_bisect_offer_records_that_work_never_started(self):
        marker = self.project.parent / "declined.json"
        with patch.dict(os.environ, {offload_host.DECLINED: str(marker),
                                    offload_host.ADMISSION_OFFER: "expired-offer",
                                    offload_host.ADMISSION_OFFER_DEADLINE: str(time.monotonic() - 1)}):
            status, output, error = self.run_here("--here", "--if-free", "gate")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertEqual(json.loads(marker.read_text()), {
            "offer": "expired-offer", "reason": "the bisect admission wait expired before the lane started"})
        self.assertFalse((self.project / ".build/queuekeeper/gate/source.json").exists())

    def test_a_bisect_stops_looking_when_the_older_half_ends_unmeasured(self):
        released = self.project.parent / "older-finished"
        settings = {"lanes": {"gate": {}}}
        offer = remote.lane_offer(self.project, settings, "gate", [], None, True, True, None, ("fake",),
                                  strict=True)
        offer.place, offer.label = resources.Place(), "gate"

        def busy(**_options):
            released.with_suffix(".aborted").touch()
            raise remote.Busy("admission timed out")

        with patch.object(offer, "attempt", side_effect=busy) as attempted, \
                patch.object(remote.time, "sleep", side_effect=AssertionError("waited after companion ended")), \
                contextlib.redirect_stderr(StringIO()):
            status = remote.wait_beside(offer, lambda _: self.fail("admitted after companion ended"),
                                        5400, remote.HERE, released)
        self.assertEqual(status, resources.BUSY)
        attempted.assert_called_once()
        self.assertFalse(released.exists())

    def test_a_bisect_stays_serial_when_there_is_no_other_mac(self):
        released = self.project.parent / "older-finished"
        for companion, here, hosts in ((remote.HERE, False, ()), (remote.HERE, True, ()),
                                       ("fake", False, ("fake",))):
            for finished in (False, True):
                with self.subTest(companion=companion, here=here, finished=finished):
                    released.unlink(missing_ok=True)
                    if finished: released.touch()
                    offer = remote.lane_offer(self.project, {"lanes": {"gate": {}}}, "gate", [], None, here, True,
                                              None, hosts, strict=True)
                    offer.choosing = here
                    # The newer half gates in turn once the worker has handled its companion's verdict.
                    with patch.object(remote, "places_for", side_effect=AssertionError("made a reservation")), \
                            patch.object(offer, "attempt", side_effect=AssertionError("sent an offer")), \
                            patch.object(remote.time, "sleep", side_effect=AssertionError("waited for an absent Mac")), \
                            contextlib.redirect_stderr(StringIO()) as error:
                        result = remote.wait_beside(offer, lambda _: self.fail("started a speculative gate"), 5400,
                                                    companion, released)
                    self.assertEqual(result, resources.BUSY)
                    self.assertIn("no other eligible Mac for the bisect" if hosts else remote.NO_MAC,
                                  error.getvalue())

    def test_a_bisect_does_not_reoffer_a_launch_that_lost_its_first_frame(self):
        initial = set(self.records())
        released = self.project.parent / "older-finished"
        end_input = released.with_suffix(".end-input")
        keeper_pid = released.with_suffix(".keeper")
        lane = runner = keeper = None
        try:
            with self.dropping(released, FAKE_END_INPUT=str(end_input), FAKE_KEEPER_PID=str(keeper_pid)):
                # Discard every receiver frame and let the transport fail while the receiver still has an open
                # input pipe. The placement owner cannot tell whether the command has run.
                keep_input = ("import os, sys, time\n"
                              "deadline = time.monotonic() + float(sys.argv[2])\n"
                              "while not os.path.exists(sys.argv[1]) and time.monotonic() < deadline: time.sleep(0.05)")
                drop = DROPPER.replace("        sys.stdout.buffer.write(line)\n        sys.stdout.buffer.flush()",
                                       "        pass")
                drop = drop.replace("    child.stdin.close()", "\n".join([
                    f"    keeper = subprocess.Popen([sys.executable, '-c', {keep_input!r},",
                    f"                               os.environ['FAKE_END_INPUT'], {str(stretched(60))!r}],",
                    "                              stdin=child.stdin, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)",
                    "    with open(os.environ['FAKE_KEEPER_PID'], 'w') as log: log.write(str(keeper.pid))",
                    "    child.stdin.close()",
                ]))
                (self.tools / "drop.py").write_text(drop)
                config_path = self.project / "queuekeeper.json"
                settings = json.loads(config_path.read_text())
                settings["lanes"]["slow"]["command"] = [sys.executable, "-c",
                    f"import os, pathlib, time; pathlib.Path('.build/slow.pid').write_text(str(os.getpid())); "
                    f"pathlib.Path({str(released)!r}).touch(); time.sleep({stretched(60)})"]
                config_path.write_text(json.dumps(settings))
                commit_all(self.project)
                with self.paired_gate(remote.HERE, released), \
                        patch.object(remote, "execute", wraps=remote.execute) as offered:
                    status, output, error = self.run_here("--offload-wait", "slow")
            lane = int((self.checkout(0) / ".build/slow.pid").read_text())
            runner = self.runner()
            os.kill(lane, 0)
            os.kill(runner, 0)
            self.assertEqual(status, lane_results.UNMEASURED, output + error)
            self.assertIn("No result from fake", error)
            offered.assert_called_once()
            self.assertFalse((self.project / ".build/queuekeeper/slow/source.json").exists())
            self.assertEqual(len(set(self.records()) - initial), 1)
        finally:
            if keeper_pid.exists(): keeper = int(keeper_pid.read_text())
            end_input.touch()
            # With no attachment, end of input stops the receiver. Wait for the exact fixture processes before
            # tearDown removes the fake farm and its journal.
            try: self.all_ended(*(pid for pid in (keeper, runner, lane) if pid is not None))
            finally:
                self.reap(keeper, runner, lane)
                for path in set(self.records()) - initial: path.unlink()

    def test_an_offload_wait_reconsiders_the_available_macs_while_never_admitting_here(self):
        # All eligible Macs are initially busy. The second one frees up while the first is still busy.
        hosts = ("fake", "second", "older-half")
        crowded = {"slots": 2, "slotsMax": 2, "busy": [0, 1], "cpuBusy": 98, "busyLimit": 90, "memory": 1}
        roomy = {**crowded, "busy": [], "cpuBusy": 10}
        capacities = {host: crowded for host in hosts}

        def execute(root, settings, host, work, **keywords):
            if host == "fake": raise remote.Busy("fixture admission refused")
            self.assertEqual(host, "second")
            self.assertEqual(work, ["run", "--here", "--if-free", "suites"])
            return 9

        def release(_seconds):
            capacities["second"] = roomy

        settings = {"lanes": {"suites": {"wholeHost": True}}}
        with farm_fixture.only(*hosts), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", side_effect=lambda host, **kw: capacities[host]) as capacity, \
                patch.object(remote, "execute", side_effect=execute) as sent, \
                patch.object(remote, "Places") as places, patch.object(remote.time, "sleep", side_effect=release), \
                patch.object(offload_host, "capacity", side_effect=AssertionError("tried here")):
            result = cli.offload_wait(self.project, settings, "suites", [], None, "older-half", None)

        self.assertEqual(result, 9)
        self.assertEqual([call.args[2] for call in sent.call_args_list], ["fake", "second"])
        self.assertEqual({call.args[0] for call in capacity.call_args_list}, {"fake", "second"})
        self.assertEqual(places.call_args.args[4], ("fake", "second"))
        places.return_value.hold.assert_called_once()
        places.return_value.leave.assert_called_once()

    def test_the_old_name_of_offload_only_is_refused_with_the_new_one_and_hidden_from_help(self):
        refused = ("queuekeeper: --build-host-only was --offload-only's former name, and is no longer "
                   "read: use --offload-only\n")
        # Refused whatever the lane and beside any other flag, before anything runs on any Mac.
        for arguments in (["gate"], ["failing"], ["build"], ["fail"], ["pair"], ["--here", "gate"],
                          ["--offload-only", "gate"], ["--if-free", "gate"], ["--serial", "pair"], ["missing"]):
            with self.subTest(arguments):
                status, output, error = self.run_here("--build-host-only", *arguments)
                self.assertEqual((status, error), (2, f"{refused}qk run {arguments[-1]}: not run (exit 2); no tests ran\n"),
                                 output + error)
        for place in ["gate", "failing", "build", "fail", "pair", "remote/gate", "remote/failing", "remote/pair"]:
            self.assertFalse((self.project / ".build/queuekeeper" / place).exists(), place)
        self.assertFalse((self.home / remote.ROOT).exists())
        # Help names only the new flag.
        with contextlib.redirect_stdout(StringIO()) as shown, self.assertRaises(SystemExit):
            cli.main(["--project", str(self.project), "run", "--help"])
        self.assertIn("--offload-only", shown.getvalue())
        self.assertNotIn("build-host", shown.getvalue())
        # The positive control: the new name offers the lane to another Mac, which runs it.
        status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())["ranOn"],
                         "fake")
        self.assertNotIn("example-project#58", error)

    def test_a_lane_stays_here_when_asked_or_when_it_says_why_or_without_a_farm_mac(self):
        # Uncommitted work would go as a snapshot, so none of these stays here for want of a commit.
        (self.project / "notes.txt").write_text("uncommitted\n")
        receipt = lambda: json.loads((self.project / ".build/queuekeeper/gate/source.json").read_text())
        for arguments in [["--here", "gate"], ["build"]]:
            with self.subTest(arguments):
                self.assertEqual(self.run_here(*arguments)[0], 0)
        self.assertEqual((receipt()["ranOn"], receipt()["hereBecause"]), ("this Mac", "--here"))
        # A farm with no Mac, and one whose only Mac is paused, send nothing.
        for macs in [(), (farm_fixture.mac("fake", state="paused"),)]:
            with self.subTest(macs), farm_fixture.only(*macs):
                self.assertEqual(self.run_here("gate")[0], 0)
                self.assertEqual(receipt()["hereBecause"], "the farm has no other Mac that takes work now")
        self.assertFalse((self.home / remote.ROOT).exists())
        # A toolkit checkout with changes no longer keeps the lane here: its tree goes as a snapshot
        # (historical issue 104).
        (self.project / ".build/queuekeeper/gate/source.json").unlink()
        (self.toolkit / "queuekeeper.json").write_text((self.toolkit / "queuekeeper.json").read_text() + "\n")
        status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("on this Mac", error)
        self.assertFalse((self.project / ".build/queuekeeper/gate/source.json").exists())
        sent = json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
        self.assertEqual((sent["ranOn"], sent["toolkitSnapshot"]), ("fake", True))

    def work_in_progress(self, checkout=None):
        """Uncommitted work of every kind on a new commit: a tracked edit beyond what is staged, a
        deletion, a new untracked file and an ignored input. Returns that commit."""
        checkout = checkout or self.project
        (checkout / ".gitignore").write_text(".build/\nignored-input.txt\n")
        for name in ["edited.txt", "deleted.txt"]: (checkout / name).write_text("committed\n")
        base = commit_all(checkout)
        (checkout / "edited.txt").write_text("staged\n")
        git(checkout, "add", "edited.txt")
        (checkout / "edited.txt").write_text("edited\n")
        (checkout / "deleted.txt").unlink()
        (checkout / "new.txt").write_text("new\n")
        (checkout / "ignored-input.txt").write_text("this Mac's own\n")
        return base

    def session(self, checkout=None):
        """What a snapshot leaves as it was: HEAD and its branch, the index and the working tree."""
        checkout = checkout or self.project
        files = {name: (checkout / name).read_text() if (checkout / name).exists() else None
                 for name in ["edited.txt", "deleted.txt", "new.txt", "ignored-input.txt"]}
        return {"HEAD": git(checkout, "rev-parse", "HEAD"), "branch": git(checkout, "symbolic-ref", "-q", "HEAD"),
                "cached": git(checkout, "diff", "--cached"), "stage": git(checkout, "ls-files", "--stage"),
                "status": git(checkout, "status", "--porcelain", "--untracked-files=all"),
                "diff": git(checkout, "diff"), "files": files}

    def index(self, checkout=None):
        return Path(git(checkout or self.project, "rev-parse", "--path-format=absolute", "--git-path", "index"))

    def test_uncommitted_work_runs_on_the_farm_mac_as_a_snapshot_and_leaves_the_session_as_it_was(self):
        base = self.work_in_progress()
        before = self.session()
        self.assertTrue(before["cached"] and before["diff"] and before["branch"], before)
        results = self.project / ".build/queuekeeper/remote/gate"
        for filtered in [[], ["--", "a"]]:
            with self.subTest(filtered):
                # Read after git status, which may refresh the index's file stats.
                index = self.index().read_bytes()
                status, output, error = self.run_here("gate", *filtered)
                self.assertEqual(status, 0, output + error)
                self.assertEqual(self.index().read_bytes(), index)
                self.assertEqual(self.session(), before)
                receipt = json.loads((results / "source.json").read_text())
                snapshot = receipt["commit"]
                self.assertEqual((receipt["head"], receipt["snapshot"], receipt["arguments"]), (base, True, filtered[1:]))
                self.assertEqual(git(self.project, "rev-parse", f"{snapshot}^@"), base)
                self.assertEqual(receipt["result"]["receipt"]["project"]["revision"], snapshot)
                self.assertIn(f"remote: sending {snapshot[:12]}, a snapshot of the working tree on {base[:12]}, to fake",
                              error)
                self.assertIn(f"gate at {snapshot[:12]}, a snapshot of the working tree on {base[:12]}, on ", error)
                # Another Mac ran the working tree: the edit rather than what is staged, without the
                # deleted file, with the new one, and without the ignored input, which stays here.
                checkout = self.checkout(0)
                self.assertEqual(git(checkout, "rev-parse", "HEAD"), snapshot)
                self.assertIn(f"Ran 2 tests in {checkout.resolve()}", (results / "run.log").read_text())
                self.assertEqual((checkout / "edited.txt").read_text(), "edited\n")
                self.assertFalse((checkout / "deleted.txt").exists())
                self.assertEqual((checkout / "new.txt").read_text(), "new\n")
                self.assertFalse((checkout / "ignored-input.txt").exists())
                self.assertNotIn("ignored-input.txt", git(self.project, "ls-tree", "-r", "--name-only", snapshot))
                self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        # No branch or other ref of the session's holds a snapshot.
        self.assertEqual(git(self.project, "for-each-ref", "--contains", snapshot), "")
        self.assertEqual(git(self.project, "stash", "list"), "")

    def test_a_snapshots_result_never_counts_as_a_pass_of_head_or_of_the_snapshot(self):
        base = self.work_in_progress()
        status, _output, error = self.run_here("gate")
        self.assertEqual(status, 0)
        # It says so as it sends the snapshot, naming what made one, and no ignored file
        # (historical issue 197).
        self.assertIn("remote: gate runs the working tree's uncommitted changes (deleted.txt, edited.txt, new.txt), "
                      "so its result is no commit's pass", error)
        receipt = self.project / ".build/queuekeeper/remote/gate/source.json"
        snapshot = json.loads(receipt.read_text())["commit"]
        self.assertEqual(json.loads(receipt.read_text())["result"]["exitStatus"], 0)
        for commit in [base, snapshot]:
            with self.subTest(commit):
                self.assertEqual(self.qk("remote", "passed", "gate", "--commit", commit)[0], 1)
                self.assertFalse((remote.store(self.project) / commit).exists())
        self.assertEqual(self.qk("remote", "passed", "gate")[0], 1)
        # Even a snapshot's receipt kept by commit counts for neither.
        for commit in [base, snapshot]:
            (remote.store(self.project) / commit).mkdir(parents=True)
            shutil.copyfile(receipt, remote.store(self.project) / commit / "gate.json")
            self.assertIsNone(remote.passed(self.project, "gate", commit))
        # The same work committed is a commit's run, and its pass counts.
        commit = commit_all(self.project)
        self.assertEqual(git(self.project, "rev-parse", f"{commit}^{{tree}}"),
                         git(self.project, "rev-parse", f"{snapshot}^{{tree}}"))
        status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("no commit's pass", error)
        self.assertEqual(json.loads(receipt.read_text())["snapshot"], False)
        self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), commit)
        self.assertEqual(self.qk("remote", "passed", "gate")[0], 0)

    def test_a_snapshot_holds_an_edit_that_kept_a_files_size_and_second_after_it_was_staged(self):
        # git trusts an entry's stats when the index is newer than the entry, in whole seconds, and
        # otherwise reads the file. Here the staging, the edit and the index all have one past second,
        # as a session's do when it stages a file and rewrites it at its size within a second, and the
        # snapshot comes later. ctime, which no test can set, is left out of git's comparison.
        git(self.project, "config", "core.trustctime", "false")
        edited = self.project / "edited.txt"
        edited.write_text("committed\n")
        base = commit_all(self.project)
        second = (int(time.time()) - 60) * 10**9
        edited.write_text("staged\n")
        os.utime(edited, ns=(second, second))
        git(self.project, "add", "edited.txt")
        edited.write_text("edited\n")
        for path in (edited, self.index()): os.utime(path, ns=(second, second))
        index = self.index().read_bytes()
        commit, head = remote.snapshot(self.project)
        self.assertEqual((git(self.project, "show", f"{commit}:edited.txt"), head), ("edited", base))
        self.assertEqual(self.index().read_bytes(), index)
        # The negative control: a copy of the index that is newer than its entries trusts the stats and
        # holds what was staged.
        copy = Path(self.temp.name) / "newer-index"
        shutil.copyfile(self.index(), copy)
        variables = {**remote.environment(), "GIT_INDEX_FILE": str(copy)}
        remote.git(self.project, "add", "-A", variables=variables)
        tree = remote.git(self.project, "write-tree", variables=variables)
        self.assertEqual(git(self.project, "show", f"{tree}:edited.txt"), "staged")
        # The session's own git, with its own index, reads the edit as the snapshot did.
        self.assertEqual(git(self.project, "diff", "--name-only"), "edited.txt")

    def test_uncommitted_work_runs_here_when_the_farm_mac_cannot_be_reached_and_stops_for_a_misconfigured_one(self):
        self.work_in_progress()
        before = self.session()
        with patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}):
            status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertIn("running gate on this Mac: fake cannot be reached", error)
        self.assertIn(f"Ran 2 tests in {self.project.resolve()}",
                      (self.project / ".build/queuekeeper/gate/run.log").read_text())
        self.assertFalse((self.project / ".build/queuekeeper/remote/gate").exists())
        shutil.rmtree(self.project / ".build/queuekeeper/gate")
        with patch.dict(os.environ, {"FAKE_DENIED": "1"}):
            status, output, error = self.run_here("gate")
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertIn("ssh reached fake but could not log in", error)
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())
        self.assertEqual(self.session(), before)

    def test_offload_only_sends_uncommitted_work_as_a_snapshot(self):
        base = self.work_in_progress()
        status, output, error = self.run_here("--offload-only", "gate", "--", "a")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
        self.assertEqual((receipt["head"], receipt["snapshot"], receipt["arguments"]), (base, True, ["a"]))
        self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), receipt["commit"])
        with self.busy_farm_mac():
            status, output, error = self.run_here("--offload-only", "gate")
        self.assertEqual(status, resources.BUSY, output + error)
        self.assertIn("queuekeeper: gate not run: fake is busy: fake did not take it", error)
        self.assertFalse((self.project / ".build/queuekeeper/gate").exists())

    def test_eng_remote_run_and_admit_send_uncommitted_work_as_a_snapshot(self):
        base = self.work_in_progress()
        before = self.session()
        status, output, error = self.qk("remote", "run", "check", "--", "a")
        self.assertEqual(status, 0, output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/check/source.json").read_text())
        self.assertEqual((receipt["head"], receipt["snapshot"]), (base, True))
        status, output, error = self.qk("remote", "admit", "--", sys.executable, "-c",
                                         "print('new is', open('new.txt').read().strip())")
        self.assertEqual(status, 0, output + error)
        self.assertIn("new is new", output)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/admit/source.json").read_text())
        self.assertEqual((receipt["head"], receipt["snapshot"]), (base, True))
        self.assertEqual(self.session(), before)

    def test_a_tree_changed_only_in_ignored_files_runs_at_head_and_a_linked_worktree_keeps_its_own_index(self):
        (self.project / ".build").mkdir()
        (self.project / ".build/input").write_text("ignored\n")
        self.assertEqual(remote.snapshot(self.project), (self.commit, self.commit))
        # A session's linked worktree has an index of its own, which the snapshot copies.
        linked = Path(self.temp.name) / "linked"
        git(self.project, "worktree", "add", "-q", "-b", "session", str(linked))
        base = self.work_in_progress(linked)
        before, index = self.session(linked), self.index(linked).read_bytes()
        main = self.index().read_bytes()
        commit, head = remote.snapshot(linked)
        self.assertEqual(head, base)
        self.assertNotEqual(commit, base)
        self.assertEqual((self.index(linked).read_bytes(), self.index().read_bytes()), (index, main))
        self.assertEqual(self.session(linked), before)
        self.assertEqual(git(linked, "show", f"{commit}:edited.txt"), "edited")
        self.assertEqual(git(linked, "ls-tree", "-r", "--name-only", commit).split(),
                         [".gitignore", "edited.txt", "new.txt", "pkg/README.md", "queuekeeper.json"])

    def test_nested_work_runs_its_lane_inside_the_admission_it_inherits(self):
        inner = [sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project), "run", "gate"]
        with patch.object(cli, "refresh_policy", return_value="policy"):
            self.assertEqual(self.qk("admit", "--", "/bin/sh", "-c", f"exec {shlex.join(inner)} >/dev/null 2>&1")[0], 0)
        self.assertIn(f"Ran 2 tests in {self.project.resolve()}",
                      (self.project / ".build/queuekeeper/gate/run.log").read_text())
        self.assertEqual(json.loads((self.project / ".build/queuekeeper/gate/source.json").read_text())["hereBecause"],
                         "nested in the admission it inherits")
        self.assertFalse((self.home / remote.ROOT).exists())

    def test_nested_work_keeps_its_own_lane_labels(self):
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["lanes"]["gate"]["labels"] = ["unity-license"]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        self.mac_settings("FAKE_SLOTS", labels=["unity-license"])
        inner = [sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project), "run", "--here", "gate"]
        nested_log = self.project.parent / "nested-label.log"
        command = ("--here", "--", "/bin/sh", "-c", f"exec {shlex.join(inner)} >{shlex.quote(str(nested_log))} 2>&1")
        gate_results = self.project / ".build/queuekeeper/gate"
        self.mac_settings("HEAVY_SLOT_DIR", labels=[])
        status, output, error = self.run_here("--here", "gate")
        self.assertEqual(status, 2, output + error)
        self.assertIn("lacks the label unity-license", output + error)
        status, output, error = self.admit_in(self.project, *command)
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertIn("lacks the label unity-license", nested_log.read_text())
        self.assertFalse(gate_results.exists())
        self.assertFalse((self.home / remote.ROOT).exists())
        self.mac_settings("HEAVY_SLOT_DIR", labels=["unity-license"])
        status, output, error = self.admit_in(self.project, *command)
        self.assertEqual(status, 0, output + error)
        self.assertIn("Ran 2 tests", (gate_results / "run.log").read_text())
        self.assertFalse((self.home / remote.ROOT).exists())

    def test_configuration_refuses_buildhost_on_any_lane_or_group_whatever_its_value(self):
        # historical issue 58 removed it. True, which sent a lane to another Mac, and false, which no longer
        # kept one here, are refused alike, on a lane of any kind and on a group, before any other check.
        refused = ("queuekeeper.json gives {} \"buildHost\", which has been removed: every heavy or "
                   "exclusive lane goes to another Mac unless it says why it stays, with \"here\": \"REASON\", so "
                   "delete {}, and rebase a checkout older than that change onto main")
        heavy = {"command": ["true"], "resource": "heavy"}
        kinds = [{"lane": heavy}, {"lane": {"command": ["true"]}}, {"lane": {**heavy, "foreground": True}},
                 {"lane": {**heavy, "here": "GPU goldens"}}, {"lane": heavy, "group": {"parallel": ["lane"], "resource": "heavy"}}]
        for lanes in kinds:
            marked = "group" if "group" in lanes else "lane"
            for value in [True, False, 1, None]:
                with self.subTest(lanes=lanes, value=value):
                    (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                        "lanes": {**lanes, marked: {**lanes[marked], "buildHost": value}}}))
                    with self.assertRaises(ValueError) as raised: config.load(self.project)
                    self.assertEqual(str(raised.exception), refused.format(marked, "it"))
        # It names every lane and group that gives it, so that one change fixes them all.
        (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", "lanes": {
            "a": {**heavy, "buildHost": True}, "b": heavy, "c": {**heavy, "buildHost": False},
            "g": {"parallel": ["b"], "resource": "heavy", "buildHost": True}}}))
        with self.assertRaises(ValueError) as raised: config.load(self.project)
        self.assertEqual(str(raised.exception), refused.format("a, c and g", "each"))
        # The positive control: the same lanes without it load, and the heavy ones go to another Mac.
        # A light lane is admitted and goes to another Mac first, as every lane does (the owner, 2026-11-07).
        for lanes, reason in zip(kinds, [None, None, None,
                                         "the lane says: GPU goldens", None]):
            with self.subTest(lanes=lanes), contextlib.redirect_stderr(StringIO()) as said:
                (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                                                                           "lanes": lanes}))
                loaded = config.load(self.project)["lanes"]
                self.assertEqual(config.stays(loaded, "group" if "group" in lanes else "lane"), reason)
            self.assertEqual(said.getvalue(), "")

    def test_a_lane_that_stays_here_says_why_and_runs_here(self):
        heavy = {"command": ["true"], "resource": "heavy"}
        invalid = {
            "a lane that stays here gives no reason": {"lane": {**heavy, "here": ""}},
            "a reason is words": {"lane": {**heavy, "here": True}},
            "a blank reason": {"lane": {**heavy, "here": "  "}},
            "a self lane runs here already": {"lane": {"command": ["true"], "resource": "self", "here": "GPU goldens"}},
            "a self foreground lane is not admitted": {"lane": {"command": ["true"], "resource": "self", "foreground": True}},
            "a group's own reason": {"other": heavy, "group": {"parallel": ["other"], "resource": "heavy", "here": ""}}}
        for case, lanes in invalid.items():
            with self.subTest(case):
                (self.project / "queuekeeper.json").write_text(json.dumps(
                    {"schemaVersion": 1, "name": "Example", "plugins": ["queuekeeper_apple"], "lanes": lanes}))
                with self.assertRaises(ValueError): config.load(self.project)
        # The positive controls: a lane, and a group, that say why, a group that runs such a lane, and a
        # lane that says nothing, which goes to another Mac.
        goldens = {"command": [sys.executable, "-c", "print('Ran 1 tests')"], "resource": "heavy",
                   "minimumTests": 1, "here": "its goldens come from this Mac's GPU"}
        lanes = {"goldens": goldens, "other": heavy,
                 "group": {"parallel": ["goldens", "other"], "resource": "heavy"},
                 "own": {"parallel": ["other"], "resource": "heavy", "here": "a measurement tied to this Mac"}}
        (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", "plugins": ["queuekeeper_apple"], "lanes": lanes}))
        loaded = config.load(self.project)["lanes"]
        self.assertEqual([config.stays(loaded, name) for name in lanes],
                         ["the lane says: its goldens come from this Mac's GPU", None,
                          "its lane goldens says: its goldens come from this Mac's GPU",
                          "the lane says: a measurement tied to this Mac"])
        # qk run runs it here, though every heavy lane that says nothing goes to another Mac.
        status, output, error = self.run_here("goldens")
        self.assertEqual(status, 0, output + error)
        self.assertTrue((self.project / ".build/queuekeeper/goldens/run.log").exists())
        self.assertFalse((self.home / remote.ROOT).exists())

    def admit_in(self, directory, *arguments):
        """qk admit run from directory, with this Mac's policy refresh left out."""
        previous = os.getcwd()
        os.chdir(directory)
        try:
            with patch.object(cli, "refresh_policy", return_value="policy"):
                return self.qk("admit", *arguments)
        finally:
            os.chdir(previous)

    def probe(self):
        """A command that appends the directory it runs in to a file outside the checkout, which the Macs
        reach: a command run here writes to this terminal, not to the output queuekeeper captures. The file is named in the
        environment, which the fake other Mac shares, since a path outside the checkout in the command's words keeps
        it here (remote.local_paths)."""
        self.ran = Path(self.temp.name) / "ran-in.txt"
        os.environ["PROBE_FILE"] = str(self.ran)
        return [sys.executable, "-c", "import os; open(os.environ['PROBE_FILE'], 'a').write(os.getcwd() + '\\n')"]

    def ran_in(self):
        return Path(self.ran.read_text().splitlines()[-1])

    def test_admit_verify_sends_a_command_to_the_farm_mac_to_run_in_the_matching_directory(self):
        probe = self.probe()
        (self.project / "pkg/new.txt").write_text("uncommitted\n")
        status, output, error = self.admit_in(self.project / "pkg", "--verify", "--", *probe)
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.ran_in(), (self.checkout(0) / "pkg").resolve())
        receipt = json.loads((self.project / ".build/queuekeeper/remote/admit/source.json").read_text())
        self.assertEqual((receipt["ranOn"], receipt["subdirectory"], receipt["snapshot"]), ("fake", "pkg", True))
        self.assertEqual((receipt["result"]["receipt"]["ranOn"], receipt["result"]["receipt"]["directory"]),
                         (offload_host.mac_name(), str((self.checkout(0) / "pkg").resolve())))
        self.assertFalse((self.project / ".build/queuekeeper/admit").exists())
        # From the checkout's root it runs in the root there.
        status, output, error = self.admit_in(self.project, "--verify", "--", *probe)
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.ran_in(), self.checkout(0).resolve())
        # Another Mac that exclusive work holds has no spare capacity by its reading, so this Mac takes the
        # command at once, as it takes a lane.
        with self.busy_farm_mac():
            status, output, error = self.admit_in(self.project / "pkg", "--verify", "--", *probe)
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.ran_in(), (self.project / "pkg").resolve())
        receipt = json.loads((self.project / ".build/queuekeeper/admit/source.json").read_text())
        self.assertEqual(receipt["ranOn"], "this Mac")
        self.assertTrue(receipt["hereBecause"].startswith("exclusive work holds fake: "), receipt)
        self.assertIn("queuekeeper: trying the command on this Mac: exclusive work holds fake: ", error)
        self.assertNotIn("remote: sending", error)
        # Another Mac over its CPU limit with nothing admitted takes the command, as its first job (the owner's
        # decision, 2026-11-17), here with more headroom than this Mac, which is over its own by further.
        shutil.rmtree(self.project / ".build/queuekeeper/admit")
        with patch.dict(os.environ, {"FAKE_BUSY_LIMIT": "0", "HEAVY_BUSY_LIMIT": "-1000"}):
            status, output, error = self.admit_in(self.project / "pkg", "--verify", "--", *probe)
        self.assertEqual(status, 0, output + error)
        self.assertIn("remote: sending", error)
        self.assertEqual(json.loads((self.project / ".build/queuekeeper/remote/admit/source.json").read_text())["ranOn"],
                         "fake")
        self.assertFalse((self.project / ".build/queuekeeper/admit").exists())
        # The negative control: --here runs it here, offering it nowhere.
        status, output, error = self.admit_in(self.project / "pkg", "--here", "--", *probe)
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.ran_in(), (self.project / "pkg").resolve())
        receipt = json.loads((self.project / ".build/queuekeeper/admit/source.json").read_text())
        self.assertEqual((receipt["ranOn"], receipt["hereBecause"]), ("this Mac", "qk admit --here"))
        self.assertNotIn("remote: sending", error)

    def test_admit_keeps_redirected_stdin_here_when_the_farm_has_room(self):
        launcher = [sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project), "admit", "--",
                    sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"]
        options = {
            "cwd": self.project,
            "env": {key: value for key, value in os.environ.items() if key != "QUEUEKEEPER_ROOT"},
            "capture_output": True,
            "timeout": stretched(120),
        }
        build = self.project / ".build/queuekeeper"
        for source, payload in [("pipe", b"pipe input\n\x00second line\n"), ("file", b"file input\n")]:
            with self.subTest(source):
                if source == "pipe":
                    result = subprocess.run(launcher, input=payload, **options)
                else:
                    source_file = Path(self.temp.name) / "stdin"
                    source_file.write_bytes(payload)
                    with source_file.open("rb") as stream:
                        result = subprocess.run(launcher, stdin=stream, **options)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                self.assertEqual(result.stdout, payload)
                reason = "its standard input is redirected"
                self.assertIn(reason, result.stderr.decode())
                receipt = json.loads((build / "admit/source.json").read_text())
                self.assertEqual((receipt["ranOn"], receipt["hereBecause"]), ("this Mac", reason))
        self.assertFalse((build / "remote/admit").exists())
        # /dev/null supplies no payload, so the same command can still take the ready farm Mac.
        result = subprocess.run(launcher, stdin=subprocess.DEVNULL, **options)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        receipt = json.loads((build / "remote/admit/source.json").read_text())
        self.assertEqual(receipt["ranOn"], "fake")

    def test_admit_verify_sends_a_command_whose_paths_hold_a_uuid_to_the_farm_mac(self):
        # A session's scratchpad path holds its UUID (#116), which names no simulator, nor does one in another word.
        probe = self.probe()
        # Nor does one in a file path argument, as a word of its own outside simctl, or after another option (#142).
        scratchpad = f"/private/tmp/claude-501/-Users-owner-project/{DUO.lower()}/scratchpad/venv/bin/python"
        status, output, error = self.admit_in(self.project, "--verify", "--", *probe, f"--run={DUO}-1",
                                              f"{DUO}.xcresult", "--session", DUO, f"--build-id={DUO}")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.ran_in(), self.checkout(0).resolve())
        receipt = json.loads((self.project / ".build/queuekeeper/remote/admit/source.json").read_text())
        self.assertEqual(receipt["ranOn"], "fake")
        # The scratchpad's path is this Mac's alone, which keeps the command here, though not for its UUID.
        status, output, error = self.admit_in(self.project, "--", *probe, scratchpad, f"--run={DUO}-1")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.ran_in(), self.project.resolve())
        self.assertIn(f"queuekeeper: running the command on this Mac: it names {scratchpad}, a path outside the checkout", error)
        self.assertNotIn("simulator", error)

    def test_admit_verify_keeps_here_what_the_farm_mac_could_not_run_as_it_runs_here(self):
        probe = self.probe()
        (self.project / ".build/scratch").mkdir(parents=True)
        outside = Path(self.temp.name) / "elsewhere"
        outside.mkdir()
        cases = [(outside, [], f"its directory {outside.resolve()} is outside the checkout"),
                 (self.project / ".build/scratch", [], "its directory .build/scratch is one Git ignores"),
                 (self.project, [str(self.project.resolve() / "pkg")], "it names this checkout's path"),
                 (self.project, [f"platform=iOS Simulator,id={DUO}"], "it names a simulator by its identifier"),
                 (self.project, ["xcrun simctl boot", DUO.lower()], "it names a simulator by its identifier"),
                 (self.project, ["-destination", f"id={DUO}"], "it names a simulator by its identifier"),
                 (self.project, ["--device", DUO.lower()], "it names a simulator by its identifier"),
                 # A hardware UDID that no entry of this Mac's record holds, as #57 refuses it without --device.
                 (self.project, [f"platform=iOS,id={PHONE}"], f"it names the hardware UDID {PHONE}"),
                 (self.project, [], "fake cannot be reached")]
        # Plain qk admit, which offers the command to another Mac first, and --verify, its synonym, alike.
        for (directory, words, said), options in zip(cases, [["--verify"], *[[]] * (len(cases) - 1)]):
            with self.subTest(said), patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"} if "reached" in said else {}):
                status, output, error = self.admit_in(directory, *options, "--", *probe, *words)
                self.assertEqual(status, 0, output + error)
                self.assertEqual(self.ran_in(), directory.resolve())
                self.assertIn(f"queuekeeper: running the command on this Mac: {said}", error)
                receipt = json.loads((self.project / ".build/queuekeeper/admit/source.json").read_text())
                self.assertEqual(receipt["ranOn"], "this Mac")
                self.assertIn(said, receipt["hereBecause"])
        self.assertFalse((self.home / remote.ROOT / "checkouts").exists())
        # Nested in an admission, it runs inside it, here, with --verify or without.
        for options in (["--verify"], []):
            with self.subTest(nested=options):
                inner = [sys.executable, str(self.toolkit / "bin/qk"), "admit", *options, "--", *probe]
                status, output, error = self.admit_in(self.project, "--here", "--", "/bin/sh", "-c",
                                                      f"exec {shlex.join(inner)} 2>/dev/null")
                self.assertEqual(status, 0, output + error)
                self.assertEqual(self.ran_in(), self.project.resolve())
                self.assertFalse((self.home / remote.ROOT / "checkouts").exists())
        # A misconfigured Mac stops it, and nothing runs here.
        shutil.rmtree(self.project / ".build/queuekeeper/admit")
        self.ran.unlink()
        with patch.dict(os.environ, {"FAKE_DENIED": "1"}):
            status, output, error = self.admit_in(self.project, "--verify", "--", *probe)
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertFalse(self.ran.exists())
        self.assertIn("then `qk admit --here`", error)
        self.assertFalse((self.project / ".build/queuekeeper/admit").exists())

    def test_bare_unittest_without_a_launcher_uses_the_toolkit_sent_to_the_farm_mac(self):
        self.assertFalse((self.project / "scripts/qk").exists())
        suite = self.project / "pkg/test_dispatch.py"
        suite.write_text(
            "import os, unittest\n"
            "from pathlib import Path\n"
            "class Dispatch(unittest.TestCase):\n"
            "    def test_toolkit(self):\n"
            "        Path('runner-toolkit').write_text(os.environ['QUEUEKEEPER_ROOT'])\n"
        )
        previous = os.getcwd()
        os.chdir(suite.parent)
        try:
            status, output, error = self.qk("unittest", "-s", ".", "test_dispatch")
        finally:
            os.chdir(previous)
        self.assertEqual(status, 0, output + error)
        results = self.project / ".build/queuekeeper/remote/admit"
        receipt = json.loads((results / "source.json").read_text())
        self.assertEqual(receipt["ranOn"], "fake")
        kit = self.checkout(0).parent / self.toolkit.name
        self.assertEqual(git(kit, "rev-parse", "HEAD"), receipt["toolkit"])
        self.assertEqual((suite.parent / "runner-toolkit").read_text(), str(kit))

    def says(self, text, status=1):
        """A command that appends the directory it runs in to the probe's file, as probe does, says text on
        standard error and exits with status."""
        self.probe()
        code = ("import os, sys; open(os.environ['PROBE_FILE'], 'a').write(os.getcwd() + '\\n'); "
                f"sys.stderr.write({text!r} + '\\n'); sys.exit({status})")
        return [sys.executable, "-c", code]

    def with_tool(self, name):
        """The environment, both Macs' here, with an executable called name on its PATH."""
        tools = Path(self.temp.name) / "tools"
        tools.mkdir(exist_ok=True)
        host_isolation.executable(tools / name, "#!/bin/sh\n")
        return patch.dict(os.environ, {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"})

    HINT = "`qk admit --here -- "

    def test_a_tool_another_mac_lacks_and_this_mac_has_is_no_verdict_and_runs_again_here(self):
        # #464: a command that failed on another Mac for a missing `quarto`, which this Mac has, says so, and runs here.
        for text in ("Traceback (most recent call last):\nFileNotFoundError: [Errno 2] No such file or directory: 'quarto'",
                     "zsh: command not found: quarto", "bash: line 1: quarto: command not found",
                     "env: quarto: No such file or directory"):
            with self.subTest(text=text), self.with_tool("quarto"):
                command = self.says(text)
                status, output, error = self.admit_in(self.project, "--", *command)
                self.assertEqual(status, 1, output + error)
                lines = self.ran.read_text().splitlines()
                self.assertEqual(Path(lines[0]), self.checkout(0).resolve())
                self.assertEqual(Path(lines[-1]), self.project.resolve())
                self.assertIn(f"this ran on fake; {self.HINT}", error)
                self.assertIn("no verdict: fake lacks `quarto`", error)
                self.assertIn("running the command again on this Mac", error)

    def test_a_tool_no_mac_has_leaves_the_failure_with_the_hint(self):
        text = "FileNotFoundError: [Errno 2] No such file or directory: 'quarto-nobody-has'"
        status, output, error = self.admit_in(self.project, "--", *self.says(text))
        self.assertEqual(status, 1, output + error)
        self.assertEqual(len(self.ran.read_text().splitlines()), 1)
        self.assertIn(f"this ran on fake; {self.HINT}", error)
        self.assertNotIn("no verdict", error)

    def test_an_ordinary_failure_leaves_the_failure_with_the_hint(self):
        with self.with_tool("quarto"):
            status, output, error = self.admit_in(self.project, "--", *self.says("FAIL: test_it (tests.Example)"))
        self.assertEqual(status, 1, output + error)
        self.assertEqual(len(self.ran.read_text().splitlines()), 1)
        self.assertIn(f"this ran on fake; {self.HINT}", error)
        self.assertNotIn("no verdict", error)

    def test_a_run_that_passed_has_no_hint_even_when_it_says_a_tool_was_not_found(self):
        with self.with_tool("quarto"):
            status, output, error = self.admit_in(self.project, "--", *self.says("zsh: command not found: quarto", 0))
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("this ran on", error)
        self.assertNotIn("no verdict", error)

    def test_a_queue_gates_command_that_lacks_a_tool_is_misconfigured_and_does_not_run_here(self):
        with self.with_tool("quarto"), patch.dict(os.environ, {remote.QUEUE_GATE: "1"}):
            status, output, error = self.admit_in(self.project, "--", *self.says("zsh: command not found: quarto"))
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertEqual(len(self.ran.read_text().splitlines()), 1)
        self.assertIn("no verdict: fake lacks `quarto`", error)

    def test_plain_admit_goes_to_the_farm_mac_first_and_here_keeps_it_on_this_mac(self):
        # The owner's decision, 2026-11-07: qk admit without --verify is offered as a lane is, another Mac first.
        probe = self.probe()
        status, output, error = self.admit_in(self.project, "--", *probe)
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.ran_in(), self.checkout(0).resolve())
        receipt = json.loads((self.project / ".build/queuekeeper/remote/admit/source.json").read_text())
        self.assertEqual((receipt["ranOn"], receipt["host"]), ("fake", "fake"))
        self.assertNotIn("provision", receipt["result"]["phases"])
        self.assertFalse((self.checkout(0) / ".build/provisioned").exists())
        self.assertFalse((self.project / ".build/queuekeeper/admit").exists())
        # Its build products stayed there, which one line says, naming --here.
        self.assertIn(f"build products and other files Git ignores stayed in {self.checkout(0)}", error)
        self.assertIn("`qk admit --here` runs it on this Mac", error)
        # --here keeps it on this Mac, and says nothing of another Mac.
        status, output, error = self.admit_in(self.project, "--here", "--", *probe)
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.ran_in(), self.project.resolve())
        receipt = json.loads((self.project / ".build/queuekeeper/admit/source.json").read_text())
        self.assertEqual((receipt["ranOn"], receipt["hereBecause"]), ("this Mac", "qk admit --here"))
        self.assertNotIn("remote: ", error)
        self.assertNotIn("build products", error)
        # Another Mac busy, plain qk admit runs here, and the receipt says why.
        shutil.rmtree(self.project / ".build/queuekeeper/admit")
        with self.busy_farm_mac():
            status, output, error = self.admit_in(self.project, "--", *probe)
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.ran_in(), self.project.resolve())
        receipt = json.loads((self.project / ".build/queuekeeper/admit/source.json").read_text())
        self.assertTrue(receipt["hereBecause"].startswith("exclusive work holds fake: "), receipt)
        self.assertNotIn("build products", error)
        # --here and --verify contradict each other.
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(StringIO()):
            self.admit_in(self.project, "--here", "--verify", "--", *probe)

    def test_admit_keeps_here_a_command_that_names_a_path_of_this_macs_alone(self):
        probe = self.probe()
        top = self.project.resolve()
        outside = "a path outside the checkout, which another Mac does not have"
        for words, said in [(["/tmp/x"], f"it names /tmp/x, {outside}"),
                            (["/private/tmp/claude-501/scratchpad/run.py"],
                             f"it names /private/tmp/claude-501/scratchpad/run.py, {outside}"),
                            ([str(self.toolkit.resolve() / "bin/qk")], f"it names {self.toolkit.resolve() / 'bin/qk'}, {outside}"),
                            (["~/notes.txt"], "it names ~/notes.txt, under this Mac's home"),
                            (["--output=/tmp/out"], f"it names /tmp/out, {outside}"),
                            (["sh", "-c", "cat /tmp/in > out.txt"], f"it names /tmp/in, {outside}"),
                            # A name that only begins like a shared root is no shared root (#379).
                            (["/binary"], f"it names /binary, {outside}"),
                            (["PATH=/usr/bin:/sbin-private"], f"it names /sbin-private, {outside}"),
                            (["PATH=/bin:/opt/homebrew-old/bin"], f"it names /opt/homebrew-old/bin, {outside}"),
                            (["PATH=/bin:/tmp/x"], f"it names /tmp/x, {outside}"),
                            # The checkout by a path that resolves to it, /var for /private/var.
                            ([str(self.project / "pkg")], f"it names this checkout's path {self.project / 'pkg'}")]:
            with self.subTest(words):
                self.assertTrue(remote.local_paths(words, top).startswith(said), remote.local_paths(words, top))
        # The controls: the system tools a command starts or uses, a URL, and paths relative to the checkout go there.
        # The fixture's Git symlink is a scratch path; this control names the actual system tool.
        which = str(Path(found).resolve()) if (found := shutil.which("git")) else None
        controls = ["/usr/bin/true", "/bin/sh", "2>/dev/null", "/opt/homebrew/bin/python3",
                    "/Applications/Xcode-beta.app/Contents/Developer", "/Library/Developer/CommandLineTools",
                    "pkg/README.md", "./pkg", "https://example.com/a/b", "--flag", *([which] if which else []),
                    # Each shared root bare as its trailing-slash spelling, as a PATH assignment names them (#379).
                    "PATH=/usr/bin:/bin:/usr/sbin:/sbin", "/bin", "/sbin/", "/usr", "/dev", "/opt/homebrew",
                    "/Library/Developer", "/Applications/Xcode.app"]
        self.assertIsNone(remote.local_paths(controls, top))
        for root in remote.SHARED_PATHS:
            with self.subTest(root=root):
                self.assertIsNone(remote.local_paths([root, root.rstrip("/"), f"PATH={root.rstrip('/')}"], top))
        # End to end: a scratch path keeps it here, naming why, and the controls go to another Mac.
        status, output, error = self.admit_in(self.project, "--", *probe, "/tmp/x")
        self.assertEqual((status, self.ran_in()), (0, self.project.resolve()), output + error)
        self.assertIn(f"queuekeeper: running the command on this Mac: it names /tmp/x, {outside}", error)
        receipt = json.loads((self.project / ".build/queuekeeper/admit/source.json").read_text())
        reason = f"it names /tmp/x, {outside}"
        self.assertEqual(receipt["hereBecause"], reason)
        entries, _unreadable = resources.read_log()
        admitted = [entry for entry in entries if entry["event"] == "admitted"]
        self.assertEqual([entry["placement"] for entry in admitted], [{"offered": False, "because": reason}])
        status, output, error = self.qk("admissions", "usage")
        self.assertEqual(status, 0, output + error)
        self.assertIn("  never offered to another Mac: 1, held ", output)
        self.assertIn(f"    {reason}: 1, held ", output)
        # An explicit interpreter PATH that spells /bin and /sbin bare is offered to another Mac (#379), and the
        # same command with a look-alike root or --here stays here.
        path = "PATH=/usr/bin:/bin:/usr/sbin:/sbin"
        status, output, error = self.admit_in(self.project, "--", *probe, path)
        self.assertEqual((status, self.ran_in()), (0, self.checkout(0).resolve()), output + error)
        self.assertEqual(json.loads((self.project / ".build/queuekeeper/remote/admit/source.json").read_text())["ranOn"],
                         "fake")
        status, output, error = self.admit_in(self.project, "--", *probe, "PATH=/usr/bin:/binary")
        self.assertEqual((status, self.ran_in()), (0, self.project.resolve()), output + error)
        self.assertIn(f"queuekeeper: running the command on this Mac: it names /binary, {outside}", error)
        status, output, error = self.admit_in(self.project, "--here", "--", *probe, path)
        self.assertEqual((status, self.ran_in()), (0, self.project.resolve()), output + error)
        self.assertEqual(json.loads((self.project / ".build/queuekeeper/admit/source.json").read_text())["hereBecause"],
                         "qk admit --here")
        self.assertNotIn("  offered to another Mac and declined:", output)
        status, output, error = self.admit_in(self.project, "--", *probe, "/usr/bin/true", "pkg/README.md")
        self.assertEqual((status, self.ran_in()), (0, self.checkout(0).resolve()), output + error)

    def test_admit_distinguishes_inline_python_source_from_its_path_literals(self):
        # Python's division operator is also pathlib's join operator, not an absolute path (#519).
        probe = self.probe()
        expression = ("from pathlib import Path; root = Path.cwd(); owner = 'qualification'; "
                      "out = root/'.build'/owner/'reproduction'; ")
        command = [*probe[:2], expression + probe[2]]
        top = self.project.resolve()
        self.assertIsNone(remote.local_paths(command, top))
        for options in (["-I", "-W", "ignore", "-X", "utf8", "-c", expression], ["-c" + expression],
                        ["-Ic", expression], ["-Ic" + expression], ["-IW", "ignore", "-c", expression]):
            with self.subTest(options):
                self.assertIsNone(remote.local_paths([sys.executable, *options], top))
        for source in ("open('/tmp/qualification')", "open(b'/tmp/qualification')",
                       "open(f'/tmp/qualification/{owner}')", "open('/tmp/qualification'", "print(~/notes)",
                       r"print('/tmp/\0')", r"print(b'/tmp/\0')", r"print('/tmp/\ud800')"):
            with self.subTest(source):
                self.assertIsNotNone(remote.local_paths([sys.executable, "-c", source], top))
        # -c after a script or module is an ordinary argument, not Python's source option.
        for prefix in ([sys.executable, "script.py"], [sys.executable, "-m", "module"],
                       [sys.executable, "-Immodule"], [sys.executable, "-IW"], ["another-runner"]):
            with self.subTest(prefix):
                self.assertIsNotNone(remote.local_paths([*prefix, "-c", expression], top))
        status, output, error = self.admit_in(self.project, "--", *command)
        self.assertEqual((status, self.ran_in()), (0, self.checkout(0).resolve()), output + error)
        self.assertNotIn("it names /owner/", error)
        # A real path in the source still keeps the command here, as does a separate argv path.
        for actual in ([*probe[:2], "from pathlib import Path; out = Path('/tmp/qualification'); " + probe[2]],
                       [*command, "/tmp/qualification"]):
            with self.subTest(actual):
                status, output, error = self.admit_in(self.project, "--", *actual)
                self.assertEqual((status, self.ran_in()), (0, top), output + error)
                self.assertIn("it names /tmp/qualification, a path outside the checkout", error)

    def test_admit_keeps_here_a_command_that_names_an_existing_file_git_ignores(self):
        # A session's scratch script under .build, which the commit sent lacks, runs here (#390).
        probe = self.probe()
        top = self.project.resolve()
        scratch = self.project / ".build/issue-52/main"
        scratch.mkdir(parents=True)
        (scratch / "stall_control.py").write_text("print('stall')\n")
        (scratch / "input.json").write_text("{}\n")
        said = "a file Git ignores, which the commit sent to another Mac lacks"
        for words, directory, named in [
                ([".build/issue-52/main/stall_control.py"], top, ".build/issue-52/main/stall_control.py"),
                (["--input=.build/issue-52/main/input.json"], top, ".build/issue-52/main/input.json"),
                (["sh", "-c", "python3 .build/issue-52/main/stall_control.py > out.txt"], top,
                 ".build/issue-52/main/stall_control.py"),
                (["../.build/issue-52/main/input.json"], top / "pkg", "../.build/issue-52/main/input.json"),
                # A < redirection's file is input, and so is a file read beside a log the script writes.
                (["sh", "-c", "swift test < .build/issue-52/main/input.json"], top, ".build/issue-52/main/input.json"),
                (["sh", "-c", "swift test > .build/issue-52/main/test.log; cat .build/issue-52/main/input.json"], top,
                 ".build/issue-52/main/input.json")]:
            with self.subTest(words):
                self.assertEqual(remote.ignored_inputs(words, top, directory), f"it names {named}, {said}; a command "
                                 "that runs or reads one runs here")
        # The controls: a tracked file, a path that does not exist yet (output the command may make there), an
        # ignored directory, such as DerivedData, a path outside the checkout, and a tracked file Git would ignore.
        outside = Path(self.temp.name) / "outside.txt"
        outside.write_text("x\n")
        controls = ["pkg/README.md", ".build/issue-52/main/missing.py", ".build/issue-52/main", ".build",
                    "--derived-data", ".build/ios-derived", os.path.relpath(outside, top), str(outside), "python3",
                    "https://example.com/.build/x"]
        self.assertIsNone(remote.ignored_inputs(controls, top, top))
        # A script's output targets, which an earlier run left behind, are no input: after a redirection, attached
        # or not, or tee with its options.
        log = ".build/issue-52/main/test.log"
        (self.project / log).write_text("an earlier run's log\n")
        for script in [f"swift test > {log} 2>&1", f"swift test >> {log}", f"swift test 2> {log}",
                       f"swift test 2>>{log}", f"swift test &> {log}", f"swift test >| {log}", f"swift test >{log}",
                       f"swift test 2>&1 | tee {log}", f"swift test | tee -a {log} .build/issue-52/main/input.json"]:
            with self.subTest(script):
                self.assertIsNone(remote.ignored_inputs(["sh", "-c", script], top, top))
        forced = self.project / ".build/tracked.txt"
        forced.write_text("tracked\n")
        subprocess.run(["git", "-C", str(top), "add", "-f", ".build/tracked.txt"], check=True, capture_output=True)
        try:
            self.assertIsNone(remote.ignored_inputs([".build/tracked.txt"], top, top))
        finally:
            subprocess.run(["git", "-C", str(top), "rm", "-q", "--cached", ".build/tracked.txt"], check=True,
                           capture_output=True)
        self.assertIsNotNone(remote.ignored_inputs([".build/tracked.txt"], top, top))
        # End to end: the scratch script keeps it here, naming the path, and the tracked control goes there.
        status, output, error = self.admit_in(self.project, "--", *probe, ".build/issue-52/main/stall_control.py")
        self.assertEqual((status, self.ran_in()), (0, top), output + error)
        self.assertIn(f"queuekeeper: running the command on this Mac: it names .build/issue-52/main/stall_control.py, {said}",
                      error)
        receipt = json.loads((self.project / ".build/queuekeeper/admit/source.json").read_text())
        self.assertIn(said, receipt["hereBecause"])
        status, output, error = self.admit_in(self.project, "--", *probe, "pkg/README.md", ".build/ios-derived")
        self.assertEqual((status, self.ran_in()), (0, self.checkout(0).resolve()), output + error)

    def test_admit_keeps_here_a_command_that_this_macs_environment_sets_up(self):
        probe = self.probe()
        for variables, said in [({"TEST_RUNNER_EXAMPLE_FLAG": "1"},
                                 "its environment sets TEST_RUNNER_EXAMPLE_FLAG, which another Mac's login shell"),
                                ({"DEVELOPER_DIR": "/Applications/Xcode.app/Contents/Developer"},
                                 "its environment selects DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer")]:
            with self.subTest(variables), patch.dict(os.environ, variables):
                status, output, error = self.admit_in(self.project, "--", *probe)
                self.assertEqual((status, self.ran_in()), (0, self.project.resolve()), output + error)
                self.assertIn(f"queuekeeper: running the command on this Mac: {said}", error)
        # The controls: a variable of another name, or none, and DEVELOPER_DIR empty, keep nothing here.
        self.assertIsNone(remote.local_environment({"RUNNER_TEST": "1", "DEVELOPER_DIR": "", "PATH": "/usr/bin"}))
        with patch.dict(os.environ, {"EXAMPLE_FLAG": "1"}):
            status, output, error = self.admit_in(self.project, "--", *probe)
        self.assertEqual((status, self.ran_in()), (0, self.checkout(0).resolve()), output + error)

    def test_admit_runs_its_command_with_what_the_plugins_add_on_the_mac_that_runs_it(self):
        # A project's plugin names, for every command, a folder of its own checkout, as the toolkit's hooks name
        # its Swift package for XcodeGen (vocaro/queuekeeper#97). Each Mac sets it from its own checkout of the
        # plugin, whatever the calling shell set, so a sender's path never reaches another Mac.
        hooks = "\n".join(["import pathlib", "from queuekeeper import plugins",
                           "def added(): return {'EXAMPLE_KIT_ROOT': str(pathlib.Path(__file__).resolve().parents[3])}",
                           "def register(): plugins.COMMAND_ENVIRONMENT.append(added)", ""])
        here, there = Path(self.temp.name) / "kit", self.home / "Development/kit"
        for kit in (here, there):
            (kit / "src/python/examplekit").mkdir(parents=True)
            (kit / "src/python/examplekit/__init__.py").write_text("")
            (kit / "src/python/examplekit/hooks.py").write_text(hooks)
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        settings["plugins"] = [{"module": "examplekit.hooks", "path": "../kit/src/python"}]
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)
        before, paths = list(plugins.COMMAND_ENVIRONMENT), list(sys.path)

        def restore():
            plugins.COMMAND_ENVIRONMENT[:] = before
            plugins.LOADED[:] = [name for name in plugins.LOADED if name != "examplekit.hooks"]
            sys.path[:] = paths
            for name in [name for name in sys.modules if name.split(".")[0] == "examplekit"]: del sys.modules[name]
        self.addCleanup(restore)
        self.probe()
        probe = [sys.executable, "-c", "import os; open(os.environ['PROBE_FILE'], 'a').write("
                 "os.getcwd() + ' ' + os.environ.get('EXAMPLE_KIT_ROOT', 'unset') + '\\n')"]
        ran = lambda: self.ran.read_text().splitlines()[-1].rsplit(" ", 1)
        with patch.dict(os.environ, {"EXAMPLE_KIT_ROOT": "/the/calling/shell's/kit"}):
            status, output, error = self.admit_in(self.project, "--", *probe)
            self.assertEqual(status, 0, output + error)
            self.assertEqual(ran(), [str(self.checkout(0).resolve()), str(there.resolve())], output + error)
            status, output, error = self.admit_in(self.project, "--here", "--", *probe)
            self.assertEqual(status, 0, output + error)
            self.assertEqual(ran(), [str(self.project.resolve()), str(here.resolve())], output + error)
            # The calling shell's own, as it was, once the commands are done.
            self.assertEqual(os.environ["EXAMPLE_KIT_ROOT"], "/the/calling/shell's/kit")

    def self_lane(self, name, inner):
        """Add a self lane whose script runs `qk admit` with inner's words twice, as a build and a run of it."""
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        admit = shlex.join([sys.executable, str(self.toolkit / "bin/qk"), "admit", *inner])
        settings["lanes"][name] = {"resource": "self", "command": ["/bin/sh", "-c", f"{admit} && {admit}"]}
        (self.project / "queuekeeper.json").write_text(json.dumps(settings))
        commit_all(self.project)

    def test_a_self_lanes_parts_stay_on_the_mac_where_the_lane_runs(self):
        probe = self.probe()
        self.self_lane("parts", ["--", *probe])
        status, output, error = self.run_here("parts")
        self.assertEqual(status, 0, output + error)
        # Both parts ran here, in the checkout, and nothing went to another Mac.
        self.assertEqual(self.ran.read_text().splitlines(), [str(self.project.resolve())] * 2)
        self.assertFalse((self.home / remote.ROOT / "checkouts").exists())
        receipt = json.loads((self.project / ".build/queuekeeper/admit/source.json").read_text())
        self.assertEqual(receipt["ranOn"], "this Mac")
        self.assertTrue(receipt["hereBecause"].startswith("a part of the self lane parts, "), receipt)
        # The mark is the lane's run's alone.
        self.assertNotIn(cli.SELF_LANE, os.environ)
        # The negative control: the same command, admitted outside a self lane, goes to another Mac.
        status, output, error = self.admit_in(self.project, "--", *probe)
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.ran_in(), self.checkout(0).resolve())
        # The category qk admissions usage counts each under.
        self.assertEqual(resources.placed(resources.read_entry(json.dumps({
            "time": "2026-11-07T00:00:00+00:00", "event": "admitted", "waited": 0, "identity": "a", "kind": "heavy",
            "label": "x",
            "placement": {"offered": False, "because": receipt["hereBecause"]}}))), ("never", "a self lane's part"))

    def edits(self, *more):
        """A command that edits the checkout it runs in, in files Git tracks, does not ignore, and ignores."""
        return [sys.executable, "-c", "import os, pathlib, sys\n"
                "pathlib.Path('pkg/README.md').write_text('a package, formatted\\n')\n"
                "pathlib.Path('pkg/generated.bin').write_bytes(bytes(range(256)))\n"
                "pathlib.Path('gone.txt').unlink()\n"
                "pathlib.Path('.build').mkdir(exist_ok=True); pathlib.Path('.build/product').write_text('built')\n"
                "for name in sys.argv[2:] + os.environ.get('EDITS', '').split(): "
                "pathlib.Path(name).write_text('there\\n')\n"
                "edit = os.environ.get('EDIT_HERE_TOO')\n"
                "if edit: pathlib.Path(edit).write_text('a session edited this meanwhile\\n')\n"
                "raise SystemExit(int(sys.argv[1]))", *more]

    def test_what_admit_changed_on_the_farm_mac_comes_back_and_is_applied_here(self):
        (self.project / "gone.txt").write_text("to be deleted\n")
        commit_all(self.project)
        # Its exit status stays the command's, a failure's too: a formatter that failed still made its edits.
        for code in (0, 4):
            with self.subTest(code=code):
                git(self.project, "reset", "-q", "--hard", "HEAD")
                git(self.project, "clean", "-q", "-f", "-d")
                status, output, error = self.admit_in(self.project, "--", *self.edits(str(code)))
                self.assertEqual(status, code, output + error)
                self.assertEqual((self.project / "pkg/README.md").read_text(), "a package, formatted\n")
                self.assertEqual((self.project / "pkg/generated.bin").read_bytes(), bytes(range(256)))
                self.assertFalse((self.project / "gone.txt").exists())
                self.assertIn("queuekeeper: applied here what the command changed on fake: ", error)
                # The index here is the session's: the changes are in the working tree alone.
                self.assertEqual(git(self.project, "diff", "--cached", "--name-only"), "")
                # Ignored products stayed there, and the checkout there is clean for the next run, at slot 0 again.
                self.assertFalse((self.project / ".build/product").exists())
                self.assertEqual((self.checkout(0) / ".build/product").read_text(), "built")
                self.assertEqual(git(self.checkout(0), "status", "--porcelain"), "")
                self.assertNotIn("passing over", error)
        # The negative control: a command that changes nothing applies nothing.
        git(self.project, "reset", "-q", "--hard", "HEAD")
        git(self.project, "clean", "-q", "-f", "-d")
        status, output, error = self.admit_in(self.project, "--", sys.executable, "-c", "pass")
        self.assertEqual(status, 0, output + error)
        self.assertNotIn("applied here", error)
        self.assertEqual(git(self.project, "status", "--porcelain"), "")

    def test_changes_that_cannot_be_applied_keep_the_patch_and_exit_unapplied(self):
        (self.project / "gone.txt").write_text("to be deleted\n")
        commit_all(self.project)
        # out.txt is ignored here alone, so the tree sent lacks it, and another Mac's command creates it.
        (self.project / ".git/info/exclude").write_text("out.txt\n")
        (self.project / "out.txt").write_text("this Mac's own\n")
        # Named in its environment: a word naming an existing file Git ignores keeps a command here (#390).
        with patch.dict(os.environ, {"EDITS": "out.txt"}):
            status, output, error = self.admit_in(self.project, "--", *self.edits("0"))
        self.assertEqual(status, remote.UNAPPLIED, output + error)
        kept = sorted((self.project.resolve() / remote.UNAPPLIED_DIRECTORY).glob("*.patch"))
        self.assertEqual(len(kept), 1, error)
        self.assertIn(f"queuekeeper: the patch is {kept[0]}", error)
        self.assertIn("git apply refused it", error)
        # git apply applies all of it or none: nothing of it reached the tree here.
        self.assertEqual((self.project / "out.txt").read_text(), "this Mac's own\n")
        self.assertEqual((self.project / "pkg/README.md").read_text(), "a package\n")
        self.assertTrue((self.project / "gone.txt").exists())
        self.assertIn(b"pkg/generated.bin", kept[0].read_bytes())
        self.assertEqual(git(self.checkout(0), "status", "--porcelain"), "")
        # The patch kept applies once the tree allows it.
        (self.project / "out.txt").unlink()
        subprocess.run(["git", "apply", "--binary", str(kept[0])], cwd=self.project, check=True)
        self.assertEqual((self.project / "pkg/README.md").read_text(), "a package, formatted\n")

    def test_changes_are_not_applied_once_the_tree_here_changed_after_it_was_sent(self):
        (self.project / "gone.txt").write_text("to be deleted\n")
        commit_all(self.project)
        notes = self.project / "notes.txt"
        # The command, running there, stands in for a session that edits the checkout here meanwhile.
        with patch.dict(os.environ, {"EDIT_HERE_TOO": str(notes)}):
            status, output, error = self.admit_in(self.project, "--", *self.edits("0"))
        self.assertEqual(status, remote.UNAPPLIED, output + error)
        self.assertIn("the working tree here changed after", error)
        self.assertIn("notes.txt", error)
        # The session's edit stays, and none of the command's changes were applied over it.
        self.assertEqual(notes.read_text(), "a session edited this meanwhile\n")
        self.assertEqual((self.project / "pkg/README.md").read_text(), "a package\n")
        self.assertTrue((self.project / "gone.txt").exists())
        kept = sorted((self.project.resolve() / remote.UNAPPLIED_DIRECTORY).glob("*.patch"))
        self.assertEqual(len(kept), 1, error)
        self.assertIn(f"queuekeeper: the patch is {kept[0]}", error)

    def admits_after_waiting(self, words, release, directory=None):
        """`qk admit -- WORDS` from directory, the checkout's pkg by default, in a process of its own: call release
        once it waits for whichever Mac admits it first, and return its status and output once it has ended."""
        log = Path(self.temp.name) / "admit.log"
        with log.open("w") as output:
            admitting = subprocess.Popen(self.quick_dispatcher("admit", "--", *words),
                                         cwd=directory or self.project / "pkg",
                                         stdout=output, stderr=subprocess.STDOUT,
                                         env={key: value for key, value in os.environ.items()
                                              if key != "QUEUEKEEPER_ROOT"})
        try:
            # Staging and provisioning the snapshot can keep working past a 120 s wall-clock deadline
            # under gate load (#149). Bound a stall instead, watching the snapshot, fake host and log;
            # the phrase still proves both admissions are waiting before release changes the sent tree.
            phrase = "the command waits for whichever Mac admits it first"
            progress = waiting.combined(waiting.files(self.project, self.toolkit, self.home / remote.ROOT),
                                        lambda: log.stat().st_size)
            waiting.wait_until(lambda: phrase in log.read_text() or admitting.poll() is not None,
                               progress, stall=120)
            self.assertIn(phrase, log.read_text())
            self.assertIsNone(admitting.poll(), log.read_text())
            release()
            admitting.wait(timeout=stretched(300))
        finally:
            if admitting.poll() is None:
                admitting.kill()
                admitting.wait()
        return admitting.returncode, log.read_text()

    def reader(self):
        """A command that writes to PROBE_FILE, as JSON, the directory it runs in, what it reads of the tree there and
        the toolkit queuekeeper gives it; with the argument edit, it also edits pkg/README.md, and it exits with its first
        argument."""
        self.ran = Path(self.temp.name) / "read.json"
        os.environ["PROBE_FILE"] = str(self.ran)
        script = ("import json, os, sys; here = os.path.join(os.getcwd(), os.pardir); "
                  "read = lambda name: open(os.path.join(here, name)).read() if os.path.exists(os.path.join(here, name)) "
                  "else None; root = os.environ.get('QUEUEKEEPER_ROOT'); "
                  "json.dump({'directory': os.getcwd(), 'new': read('new.txt'), 'edited': read('edited.txt'), "
                  "'provisioned': os.path.exists(os.path.join(here, '.build', 'provisioned')), 'toolkit': root, "
                  "'real': root and os.path.realpath(root), "
                  "'settings': open(os.path.join(root, 'queuekeeper.json')).read() if root else None}, "
                  "open(os.environ['PROBE_FILE'], 'w'))\n"
                  "if 'edit' in sys.argv[2:]: open('README.md', 'a').write('formatted\\n')\n"
                  "sys.exit(int(sys.argv[1]))")
        return [sys.executable, "-c", script]

    def read(self):
        return json.loads(self.ran.read_text())

    def worktrees(self, checkout):
        return [line for line in git(checkout, "worktree", "list", "--porcelain").splitlines()
                if line.startswith("worktree ")]

    def test_a_command_this_mac_takes_after_waiting_runs_in_place_when_the_tree_is_unchanged(self):
        # historical issue 276: a command sent to a declining other Mac waited here behind a gate, then refused over
        # a documentation edit the session made meanwhile, with nothing run.
        self.work_in_progress()
        reader, receipt_file = self.reader(), self.project / ".build/queuekeeper/admit/source.json"
        with contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            # The control: a tree still the one sent runs in place, in the session's checkout.
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            status, output = self.admits_after_waiting([*reader, "0"], here.close)
            self.assertEqual(status, 0, output)
            self.assertIn("remote: sending ", output)
            self.assertEqual(Path(self.read()["directory"]), (self.project / "pkg").resolve())
            self.assertIsNone(self.read()["toolkit"])
            receipt = json.loads(receipt_file.read_text())
            self.assertNotIn("sentTree", receipt)
            self.assertEqual(receipt["project"], config.source_identity(self.project))

    def test_a_command_this_mac_takes_after_the_tree_changed_runs_from_what_was_sent(self):
        self.work_in_progress()
        reader, receipt_file = self.reader(), self.project / ".build/queuekeeper/admit/source.json"
        with contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                (self.project / "new.txt").unlink()
                (self.project / "edited.txt").write_text("edited again\n")
                here.close()
            status, output = self.admits_after_waiting([*reader, "0"], change)
            self.assertEqual(status, 0, output)
            self.assertNotIn("not run on this Mac", output)
            self.assertIn("queuekeeper: the command runs on this Mac from what was sent, ", output)
            self.assertIn("D\tnew.txt", output)
            read = self.read()
            # The raw command reads the sent tree in its matching directory.
            ran = Path(read["directory"])
            self.assertEqual((ran.name, ran.parent.name), ("pkg", "example"))
            self.assertTrue(ran.parent.parent.name.startswith(remote.SENT_TREE_PREFIX), ran)
            self.assertEqual((read["new"], read["edited"], read["provisioned"]), ("new\n", "edited\n", False))
            # The toolkit beside it is the toolkit's checkout, whose tree is still the one sent.
            self.assertEqual(Path(read["toolkit"]), ran.parent.parent / "example-project")
            self.assertEqual(Path(read["real"]), self.toolkit.resolve())
            # The session's edits stay, and the worktree and its directory are gone.
            self.assertFalse((self.project / "new.txt").exists())
            self.assertEqual((self.project / "edited.txt").read_text(), "edited again\n")
            self.assertFalse(ran.parent.parent.exists())
            self.assertEqual(self.worktrees(self.project), [f"worktree {self.project.resolve()}"])
            receipt = json.loads(receipt_file.read_text())
            sent = re.search(r"remote: sending (\w+), a snapshot of the working tree", output).group(1)
            self.assertTrue(receipt["sent"].startswith(sent), receipt)
            # The tree the run read: the commit sent, with no changes of its own.
            self.assertEqual(receipt["project"]["revision"], receipt["sent"])
            self.assertEqual(receipt["sentTree"]["moved"][0]["tree"], "working tree")
            self.assertEqual(receipt["exitStatus"], 0)

    def test_a_failing_command_run_from_what_was_sent_keeps_its_edits_off_the_changed_tree(self):
        self.work_in_progress()
        reader, receipt_file = self.reader(), self.project / ".build/queuekeeper/admit/source.json"
        with contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                (self.project / "notes.txt").write_text("a session edited this meanwhile\n")
                here.close()
            status, output = self.admits_after_waiting([*reader, "4", "edit"], change)
            # What it changed is not applied over the session's edit, as from another Mac, and the patch is kept.
            self.assertEqual(status, remote.UNAPPLIED, output)
            self.assertIn("queuekeeper: what the command changed in the worktree of what was sent (pkg/README.md) was not "
                          "applied here: the working tree here changed after", output)
            kept = sorted((self.project.resolve() / remote.UNAPPLIED_DIRECTORY).glob("*.patch"))
            self.assertEqual(len(kept), 1, output)
            self.assertIn(b"formatted", kept[0].read_bytes())
            self.assertEqual((self.project / "pkg/README.md").read_text(), "a package\n")
            self.assertFalse(Path(self.read()["directory"]).parent.parent.exists())
            self.assertEqual(self.worktrees(self.project), [f"worktree {self.project.resolve()}"])
            self.assertEqual(json.loads(receipt_file.read_text())["exitStatus"], remote.UNAPPLIED)

    def test_a_failing_command_run_from_what_was_sent_keeps_its_exit_status(self):
        self.work_in_progress()
        reader = self.reader()
        with contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                (self.project / "notes.txt").write_text("a session edited this meanwhile\n")
                here.close()
            status, output = self.admits_after_waiting([*reader, "4"], change)
            self.assertEqual(status, 4, output)
            self.assertFalse(Path(self.read()["directory"]).parent.parent.exists())
            self.assertEqual(self.worktrees(self.project), [f"worktree {self.project.resolve()}"])

    def test_a_command_this_mac_takes_after_the_toolkit_changed_runs_from_what_was_sent(self):
        self.work_in_progress()
        reader = self.reader()
        # The toolkit's tree is held to what was sent the same way: a worktree of it at the commit sent goes beside.
        settings = self.toolkit / "queuekeeper.json"
        sent_settings = settings.read_text()
        with contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_farm_mac())
            def change():
                settings.write_text(sent_settings + "\n")
                here.close()
            status, output = self.admits_after_waiting([*reader, "0"], change)
            self.assertEqual(status, 0, output)
            self.assertIn("the toolkit's working tree changed after ", output)
            read = self.read()
            self.assertEqual(read["real"], str(Path(read["toolkit"])))
            self.assertEqual(read["settings"], sent_settings)
            self.assertEqual(settings.read_text(), sent_settings + "\n")
            self.assertFalse(Path(read["directory"]).parent.parent.exists())
            self.assertEqual(self.worktrees(self.toolkit), [f"worktree {self.toolkit.resolve()}"])
            self.assertEqual(self.worktrees(self.project), [f"worktree {self.project.resolve()}"])

    def test_the_toolkit_runs_itself_without_a_second_checkout(self):
        settings = json.loads((self.toolkit / "queuekeeper.json").read_text())
        # Heavy, so another Mac's policy refresh fetches the toolkit's origin from its own checkout.
        settings["lanes"] = {"check": {"command": [sys.executable, "-c", "print('Ran 1 tests')"], "minimumTests": 1,
                                       "resource": "heavy"}}
        (self.toolkit / "queuekeeper.json").write_text(json.dumps(settings))
        commit = commit_all(self.toolkit)
        with contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()) as error:
            self.assertEqual(cli.main(["--project", str(self.toolkit), "remote", "run", "check"]), 0, error.getvalue())
        slot = self.home / remote.ROOT / "checkouts/example-project/0"
        self.assertEqual([path.name for path in slot.iterdir()], ["example-project"])
        self.assertEqual(git(slot / "example-project", "rev-parse", "HEAD"), commit)
        self.assertEqual([path.name for path in (self.home / remote.ROOT / "repositories").iterdir()],
                         ["example-project.git"])

    def relaying(self, **variables):
        """RELAYING_SSH in front of the stand-in ssh while the block runs, with these variables."""
        real, ssh = self.tools / "fake-ssh", self.tools / "ssh"
        if not real.exists():
            ssh.rename(real)
            ssh.write_text(RELAYING_SSH)
            host_isolation.executable(ssh)
            (self.tools / "relay.py").write_text(RELAY)
        return patch.dict(os.environ, {"FAKE_SSH_REAL": str(real), "FAKE_RELAY": str(self.tools / "relay.py"),
                                       "FAKE_PYTHON": sys.executable, "FAKE_PASSED": str(self.passed_file()),
                                       **variables})

    def passed_file(self):
        return Path(self.temp.name) / "passed"

    def passed(self):
        """The bytes that reached receive-pack in each push since the last call, as RELAY counted them."""
        counted = self.passed_file()
        found = [int(line) for line in counted.read_text().split()] if counted.exists() else []
        counted.unlink(missing_ok=True)
        return found

    def bare(self, name="example"):
        return self.home / remote.ROOT / f"repositories/{name}.git"

    def dispatched(self, lane="check"):
        """Run `qk remote run LANE`; return the bytes that reached the project's receive-pack and the
        receipt."""
        status, output, error = self.qk("remote", "run", lane)
        self.assertEqual(status, 0, output + error)
        passed = self.passed()
        # The project's push comes first, then the toolkit's.
        self.assertEqual(len(passed), 2, error)
        return passed[0], json.loads((self.project / f".build/queuekeeper/remote/{lane}/source.json").read_text()), error

    def test_a_push_sends_only_what_the_farm_macs_checkouts_lack(self):
        (self.project / "large.bin").write_bytes(os.urandom(LARGE))
        first = commit_all(self.project)
        kit = git(self.toolkit, "rev-parse", "HEAD")
        cached = lambda: git(self.bare(), "for-each-ref", "--format=%(refname)", offload_host.CACHE).split()
        with self.relaying():
            # Cold: another Mac holds nothing, so the whole history goes. Placing it deletes the ref that
            # carried it; its checkout holds it, detached. The same commit again: another Mac names what
            # its checkout holds, and nothing goes.
            cold, receipt, error = self.dispatched()
            self.assertEqual(git(self.bare(), "for-each-ref", remote.REF), "")
            passed, again, said = self.dispatched()
            self.assertGreaterEqual(cold, LARGE)
            self.assertLess(passed, 64 << 10)
            sent = receipt["preparation"]["sends"][0]
            self.assertEqual((sent["commit"], sent["status"], sent["transfer"], sent["advertised"]), (first, 0, "cold", 0))
            self.assertGreaterEqual(sent["bytes"], LARGE)
            self.assertEqual(list(sent["phases"]), ["connect", "pack", "transfer", "receiver"])
            self.assertEqual(sent["pushNegotiate"], None)
            self.assertIn(f"remote: sent {first[:12]} to ~/{remote.ROOT}/repositories/example.git in ", error)
            self.assertIn("cold: another Mac's checkouts hold no commit; it sent ", error)
            receipt, error = again, said
            sent = receipt["preparation"]["sends"][0]
            self.assertEqual((sent["transfer"], sent["advertised"], sent["held"], sent["objects"]), ("warm", 1, 1, 0))
            self.assertIn("it sent nothing, the commit being there", error)
            self.assertEqual(receipt["preparation"]["sends"][1]["transfer"], "warm")
            self.assertEqual(cached(), [offload_host.CACHE + first])
            # A small change on it: only the new objects go.
            (self.project / "README.md").write_text("a small change\n")
            second = commit_all(self.project)
            passed, receipt, error = self.dispatched()
            self.assertLess(passed, 64 << 10)
            sent = receipt["preparation"]["sends"][0]
            self.assertEqual((sent["commit"], sent["transfer"]), (second, "warm"))
            self.assertLessEqual(sent["objects"], 3)
            self.assertLess(sent["bytes"], 4 << 10)
            self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), second)
            self.assertEqual(git(self.checkout(0).parent / "example-project", "rev-parse", "HEAD"), kit)
            # A repository whose checkouts hold its commits only as detached worktrees, as one prepared before
            # historical issue 67 does. The negative control: pushed as queuekeeper pushed then, without the refs,
            # the next change takes its whole history along.
            for ref in cached(): git(self.bare(), "update-ref", "-d", ref)
            (self.project / "README.md").write_text("another change\n")
            third = commit_all(self.project)
            with contextlib.redirect_stderr(StringIO()):
                sent = remote.send(self.project, "fake", f"{remote.ROOT}/repositories/example.git", third)
            self.assertGreaterEqual(self.passed()[0], LARGE)
            self.assertEqual((sent["status"], sent["transfer"]), (0, "unknown"))
            git(self.bare(), "update-ref", "-d", f"{remote.REF}{third}")
            # Once the preparing connection names what the checkouts hold, the next change goes alone.
            (self.project / "README.md").write_text("a third change\n")
            fourth = commit_all(self.project)
            passed, receipt, error = self.dispatched()
            self.assertLess(passed, 64 << 10)
            self.assertEqual(receipt["preparation"]["sends"][0]["transfer"], "warm")
            self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), fourth)
            # A missing cache: with the checkout gone, the refs go too, and the whole history again, although
            # its objects are still there.
            git(self.bare(), "worktree", "remove", "--force", str(self.checkout(0)))
            (self.project / "README.md").write_text("a fourth change\n")
            fifth = commit_all(self.project)
            passed, receipt, error = self.dispatched()
            self.assertGreaterEqual(passed, LARGE)
            sent = receipt["preparation"]["sends"][0]
            self.assertEqual((sent["transfer"], sent["advertised"]), ("cold", 0))
            self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), fifth)
        # The preparation's other parts, another Mac's, and the queue's wait apart from them.
        seconds = receipt["preparation"]["seconds"]
        self.assertEqual(sorted(seconds), ["connection", "send", "staging"])
        self.assertEqual(sorted(receipt["result"]["phases"]), ["claim", "place", "provision", "work"])
        self.assertIsInstance(receipt["result"]["receipt"]["queueSeconds"], float)
        for side in ("here", "there"): self.assertTrue(receipt["preparation"]["git"][side].startswith("git version "))
        self.assertIn("remote: before the queue: here, staging ", error)
        self.assertIn("; then the queue's wait, ", error)
        # Each checkout's commit, and nothing else, is named: as many refs as checkouts at most.
        self.assertEqual(cached(), [offload_host.CACHE + fifth])

    def test_a_failed_push_negotiation_is_said_and_recorded_and_the_push_goes_on(self):
        negotiate = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "push.negotiate", "GIT_CONFIG_VALUE_0": "true"}
        failed = "warning: push negotiation failed; proceeding anyway with push"
        # Without protocol v2 at another Mac, Git says that negotiation failed, and pushes all the same.
        with self.relaying(FAKE_DROP_PROTOCOL="1", **negotiate):
            passed, receipt, error = self.dispatched()
        self.assertIn(f"remote: git push said: {failed}", error)
        for sent in receipt["preparation"]["sends"]:
            self.assertEqual((sent["status"], sent["pushNegotiate"], sent["negotiationFailed"]), (0, "true", True))
            self.assertIn(failed, sent["said"])
        self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), self.commit)
        # The positive control: with protocol v2 there, it negotiates, and a push says nothing beyond its progress.
        (self.project / "README.md").write_text("next\n")
        commit = commit_all(self.project)
        with self.relaying(**negotiate):
            passed, receipt, error = self.dispatched()
        self.assertNotIn("remote: git push said:", error)
        for sent in receipt["preparation"]["sends"]:
            self.assertEqual((sent["status"], sent["negotiationFailed"], sent["said"]), (0, False, []))
        self.assertEqual(git(self.checkout(0), "rev-parse", "HEAD"), commit)

    def throttled(self):
        """A commit with LARGE bytes that the relay takes about 26 s to pass, and the file that names the
        relay's PID and receive-pack's once it has started."""
        (self.project / "large.bin").write_bytes(os.urandom(LARGE))
        return commit_all(self.project), Path(self.temp.name) / "throttled"

    def ended(self, marker):
        """Wait, up to 30 s stretched by load, for the processes the throttled relay's marker names to end."""
        for pid in [int(word) for word in marker.read_text().split()]:
            deadline = time.monotonic() + stretched(30)
            while time.monotonic() < deadline:
                try: os.kill(pid, 0)
                except ProcessLookupError: break
                time.sleep(0.05)
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def nothing_received(self, commit):
        """Another Mac's repository holds nothing of a push that did not finish: not its commit, any object or
        its ref. receive-pack, which the closed connection ends with SIGPIPE, can leave its quarantine directory
        outside the repository's objects, which Git's prune removes."""
        self.assertNotEqual(subprocess.run(["git", "--git-dir", str(self.bare()), "cat-file", "-e", commit],
                                           capture_output=True).returncode, 0)
        counted = dict(line.split(": ") for line in git(self.bare(), "count-objects", "-v").splitlines())
        self.assertEqual((counted["count"], counted["in-pack"]), ("0", "0"))
        self.assertEqual([path.name for path in (self.bare() / "objects").iterdir() if path.name not in ("info", "pack")
                          and not path.name.startswith("tmp_objdir-incoming-")], [])
        self.assertEqual(git(self.bare(), "for-each-ref", remote.REF), "")
        self.assertFalse(self.checkout(0).exists())

    def failure_record(self, lane):
        records = list((self.project / ".build/queuekeeper/remote" / remote.DISPATCHES / lane).glob("*/source.json"))
        self.assertEqual(len(records), 1, records)
        record = json.loads(records[0].read_text())
        self.assertEqual((record["stage"], record["outcome"]), ("preparation", "failed-or-interrupted"))
        self.assertNotIn("result", record)
        return record

    # Fixed: the 2 s send bound is the behavior under test; its full-speed control below stretches it (#120).
    @patch.object(remote, "SEND_TIMEOUT", 2)
    def test_a_push_that_outlasts_its_bound_is_stopped_and_leaves_its_record_and_nothing_there(self):
        commit, marker = self.throttled()
        with self.relaying(FAKE_THROTTLE=str(32 << 10), FAKE_THROTTLED=str(marker)):
            started = time.monotonic()
            status, output, error = self.run_here("gate")
            # Stretched by load: at loads of 170 to 770 its stop took 46 to 155 s (#120). The stop itself is
            # proven below, by the timed-out send and nothing received.
            self.assertLess(time.monotonic() - started, stretched(20))
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertIn(f"queuekeeper: gate not run: the push of {commit[:12]} into ~/{remote.ROOT}/repositories/example.git on "
                      "fake did not finish in 2s and was stopped, so nothing ran there: ", error)
        self.ended(marker)
        self.nothing_received(commit)
        # Nothing ran here either, and the latest results hold no run of it.
        for place in (".build/queuekeeper/gate", ".build/queuekeeper/remote/gate"):
            self.assertFalse((self.project / place).exists())
        sent = self.failure_record("gate")["preparation"]["sends"][0]
        self.assertTrue(sent["timedOut"])
        self.assertNotEqual(sent["status"], 0)
        self.assertGreaterEqual(sent["seconds"], 2)
        self.assertIn("nothing ran on fake; the record of what was sent is ", error)
        self.assertEqual(self.qk("remote", "passed", "gate")[0], 1)
        # The positive control: at full speed the same commit goes, cold, and runs, within a bound stretched by
        # load: at a load of 280 on 18 cores this push outlasted 2 s twice (#120).
        with self.relaying(), patch.object(remote, "SEND_TIMEOUT", stretched(2)):
            status, output, error = self.run_here("gate")
        self.assertEqual(status, 0, output + error)
        self.assertGreaterEqual(self.passed()[0], LARGE)
        receipt = json.loads((self.project / ".build/queuekeeper/remote/gate/source.json").read_text())
        self.assertEqual(receipt["preparation"]["sends"][0]["transfer"], "cold")
        self.assertEqual(self.qk("remote", "passed", "gate")[0], 0)

    def test_a_stop_during_a_push_ends_it_at_once_and_runs_nothing(self):
        commit, marker = self.throttled()
        with self.relaying(FAKE_THROTTLE=str(32 << 10), FAKE_THROTTLED=str(marker)):
            dispatcher = subprocess.Popen([sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project),
                                           "remote", "run", "check"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                          preexec_fn=host_isolation.default_signals)
            try:
                deadline = time.monotonic() + stretched(60)
                while not marker.exists() and dispatcher.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(marker.exists(), dispatcher.stdout.read().decode() if dispatcher.poll() is not None else "")
                time.sleep(0.5)
                stopped = time.monotonic()
                dispatcher.send_signal(signal.SIGTERM)
                output = dispatcher.communicate(timeout=stretched(60))[0].decode()
            finally:
                if dispatcher.poll() is None:
                    dispatcher.kill()
                    dispatcher.communicate()
        # The push alone would take about 26 s more. Stretched by load, as #120's ceiling is: the stop itself is
        # proven below, by the SIGTERM status, nothing received and the record of the stopped send.
        self.assertLess(time.monotonic() - stopped, stretched(10), output)
        self.assertEqual(dispatcher.returncode, -signal.SIGTERM, output)
        self.ended(marker)
        self.nothing_received(commit)
        record = self.failure_record("check")
        self.assertIn(f"Stopped by SIGTERM while sending {commit[:12]} to fake", record["error"])
        self.assertTrue(record["preparation"]["sends"][0]["stopped"])
        self.assertFalse((self.project / ".build/queuekeeper/remote/check").exists())

    def test_concurrent_dispatches_of_one_commit_each_keep_their_own_results(self):
        # Two `qk remote admit` dispatches at once send one commit and file their results under one name,
        # the second held as the code before historical issue 67 could be (BARRIER_DRIVER): first to another
        # Mac that has no repository yet, then with a new commit to one that has.
        base, barrier = self.project / ".build/queuekeeper/remote", Path(self.temp.name) / "barrier"
        commit, filed = self.commit, set()
        for state in ("fresh", "warm"):
            with self.subTest(state):
                if state == "warm":
                    (self.project / "README.md").write_text("next\n")
                    commit = commit_all(self.project)
                shutil.rmtree(barrier, ignore_errors=True)
                barrier.mkdir()
                dispatchers = {}
                # The two dispatches wait for each other at the barrier this long, stretched by load.
                with patch.dict(os.environ, {"FAKE_BARRIER": str(barrier), "FAKE_BARRIER_LIMIT": str(stretched(10))}):
                    for label in ("first", "second"):
                        dispatchers[label] = subprocess.Popen(
                            [sys.executable, "-c", BARRIER_DRIVER, str(self.toolkit / "src/python"), "--project",
                             str(self.project), "remote", "admit", "--", sys.executable, "-c", f"print('ran {label}')"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    outputs = {label: dispatcher.communicate(timeout=stretched(300))[0].decode()
                               for label, dispatcher in dispatchers.items()}
                for label, dispatcher in dispatchers.items():
                    self.assertEqual(dispatcher.returncode, 0, outputs[label])
                # Each filed its own directory and named it. Both passed, so the one filed first goes when the
                # other files, unless its process still runs then, and the other names it as removed (superseded).
                own = {label: Path(re.search(r"this dispatch's alone in (\S+)", outputs[label])[1]).resolve()
                       for label in dispatchers}
                self.assertNotEqual(own["first"], own["second"])
                receipts = {}
                for label, directory in own.items():
                    if not directory.exists():
                        other = outputs["second" if label == "first" else "first"]
                        self.assertRegex(other, rf"remote: removed \S*{re.escape(directory.name)}: it passed")
                        continue
                    receipt = json.loads((directory / "source.json").read_text())
                    self.assertEqual(receipt["work"][-1], f"print('ran {label}')")
                    receipts[label] = receipt
                    self.assertEqual((directory / "output.log").read_text().splitlines()[-1], f"ran {label}")
                    self.assertEqual((receipt["commit"], receipt["result"]["exitStatus"]), (commit, 0))
                    # Each push succeeded, or lost the race for the commit's ref to the other's.
                    for sent in receipt["preparation"]["sends"]:
                        self.assertTrue(sent["status"] == 0 or "race" in sent, sent)
                self.assertTrue(receipts)
                # The fresh round's passes went once the warm round filed, their processes ended.
                self.assertFalse(any(path.exists() for path in filed))
                filed |= set(own.values())
                # The latest is one of them, whole, and nothing staged is left.
                self.assertIn(json.loads((base / "admit/source.json").read_text()), list(receipts.values()))
                self.assertEqual(sorted(path.name for path in base.iterdir()),
                                 sorted([remote.DISPATCHES, ".admit.lock", "admit"]))
                self.assertEqual({git(self.checkout(slot), "rev-parse", "HEAD") for slot in (0, 1)}, {commit})


class KeptSlotsTests(unittest.TestCase):
    """remote.spare treats a Mac whose admission keeps the guaranteed slots for a whole-host lane queued ahead as
    admission does, so that queuekeeper offers no work there that would be held back or compete with it (#186)."""
    IDLE = {"slots": 3, "slotsMax": 5, "busy": [], "load": 2.0, "cpuBusy": 20.0, "busyLimit": 75.0, "wholeHost": [],
            "exclusive": []}
    HELD = "the guaranteed slots of another Mac are kept for a whole-host lane queued ahead: ExampleLibrary gate"

    def test_kept_guaranteed_slots_leave_only_the_slots_beyond_them(self):
        kept = {**self.IDLE, "kept": "ExampleLibrary gate"}
        cases = [
            # A lighter lane still goes beyond the guaranteed slots, as admission admits it, while one is free.
            (kept, {}, None),
            ({**kept, "busy": [3]}, {}, None),
            ({**kept, "busy": [3, 4]}, {},
             f"{self.HELD}, and every slot beyond them up to HEAVY_SLOTS_MAX=5 (another Mac's limit) is busy"),
            ({**kept, "slotsMax": 3}, {},
             f"{self.HELD}, and every slot beyond them up to HEAVY_SLOTS_MAX=3 (another Mac's limit) is busy"),
            # Beyond them, the CPU's busy share still bounds it.
            ({**kept, "cpuBusy": 80.0}, {}, "another Mac is busy (CPU 80% busy, at or above its HEAVY_BUSY_LIMIT=75%)"),
            # A whole-host or exclusive lane waits its turn behind it, however idle the Mac is.
            (kept, {"whole_host": True}, f"{self.HELD}, which the lane would wait behind"),
            (kept, {"exclusive": True}, f"{self.HELD}, which the lane would wait behind"),
            # The negative controls: a reading that keeps nothing, an older toolkit's without kept and a malformed
            # one judge the slots as before, a lighter lane with every guaranteed one busy needing one beyond them.
            ({**self.IDLE, "kept": None}, {"whole_host": True}, None),
            (self.IDLE, {"whole_host": True}, None),
            ({**self.IDLE, "kept": ""}, {"exclusive": True}, None),
            ({**self.IDLE, "kept": 7, "busy": [3, 4]}, {}, None),
            ({**self.IDLE, "kept": None, "busy": [0, 1, 2]}, {}, None),
            ({**self.IDLE, "kept": None, "busy": [0, 1, 2, 3, 4]}, {},
             "every guaranteed slot of another Mac is busy (HEAVY_SLOTS=3)"),
            ({**self.IDLE, "kept": None, "busy": [0, 1, 2], "cpuBusy": 80.0}, {},
             "another Mac is busy (CPU 80% busy, at or above its HEAVY_BUSY_LIMIT=75%) and admitted work runs there, so "
             "it takes no more"),
        ]
        for reading, need, expected in cases:
            with self.subTest(reading=reading, need=need):
                self.assertEqual(remote.spare(reading, "another Mac", **need), expected)
        # A whole-host lane running there, or exclusive work, still says so first.
        self.assertEqual(remote.spare({**kept, "wholeHost": ["ExampleProject gate"]}, "another Mac"),
                         "another Mac is running a whole-host lane: ExampleProject gate")

    def test_a_whole_host_lane_kept_for_keeps_every_slot_and_one_that_waits_needs_every_slot_free(self):
        """vocaro/queuekeeper#536: a whole-host lane runs alone, so it waits for the slots beyond the guaranteed ones
        too, and while it waits it keeps every slot from later work (keptAll). Backfill there is for that Mac's
        admission to judge, from the work's history there (#533); placement counts no room for it. A wide lane queued
        ahead keeps the guaranteed slots only, as before (keptAll false)."""
        every = "every slot of another Mac is kept for a whole-host lane queued ahead: ExampleLibrary gate"
        kept = {**self.IDLE, "kept": "ExampleLibrary gate", "keptAll": True}
        cases = [
            (kept, {}, every),
            ({**kept, "busy": [3]}, {}, every),
            (kept, {"whole_host": True}, f"{every}, which the lane would wait behind"),
            (kept, {"width": 2}, f"{every}, which the lane would wait behind"),
            # A wide lane kept for: the slots beyond the guaranteed ones are still open.
            ({**kept, "keptAll": False}, {}, None),
            # A whole-host lane needs the slots beyond the guaranteed ones free too.
            ({**self.IDLE, "busy": [3]}, {"whole_host": True},
             "a whole-host lane runs alone and needs every slot of another Mac up to HEAVY_SLOTS_MAX=5 (another Mac's "
             "limit) free, and 1 beyond the guaranteed ones is busy"),
            ({**self.IDLE, "busy": [3, 4]}, {"whole_host": True},
             "a whole-host lane runs alone and needs every slot of another Mac up to HEAVY_SLOTS_MAX=5 (another Mac's "
             "limit) free, and 2 beyond the guaranteed ones are busy"),
            # A wide lane below the guaranteed slots still shares with work beyond them.
            ({**self.IDLE, "busy": [3]}, {"width": 2}, None),
        ]
        for reading, need, expected in cases:
            with self.subTest(reading=reading, need=need):
                self.assertEqual(remote.spare(reading, "another Mac", **need), expected)

    def test_exclusive_work_queued_ahead_leaves_no_spare_capacity_for_any_lane(self):
        """Admission holds every later request behind a live exclusive request queued ahead, so a Mac whose reading
        reports one (queuedExclusive) has no spare capacity for any lane, however idle it is (#191)."""
        queued = {**self.IDLE, "queuedExclusive": "bench", "kept": None}
        refused = "exclusive work is queued ahead on another Mac: bench"
        for need in [{}, {"whole_host": True}, {"exclusive": True}]:
            with self.subTest(need=need):
                self.assertEqual(remote.spare(queued, "another Mac", **need), refused)
                # The negative controls: a reading that reports none, an older toolkit's without the key and a
                # malformed one find the idle Mac's capacity as before.
                for reading in [{**self.IDLE, "queuedExclusive": None}, self.IDLE, {**self.IDLE, "queuedExclusive": ""},
                                {**self.IDLE, "queuedExclusive": 7}]:
                    self.assertIsNone(remote.spare(reading, "another Mac", **need), reading)
        # Work running there still says so first.
        self.assertEqual(remote.spare({**queued, "exclusive": ["simulator bench"]}, "another Mac"),
                         "exclusive work holds another Mac: simulator bench")
        # So queuekeeper sends the lane to this Mac's queue when only another Mac has exclusive work queued.
        offered = remote.Offer("gate", "", lambda host, sent: 0)
        with patch.object(remote, "capacity_there", return_value={**queued, "screen": None}), \
                patch.object(remote.offload_host, "capacity", return_value={**self.IDLE, "screen": None}):
            self.assertEqual(farm_fixture.choice(offered), refused.replace("another Mac", "fake"))

    def test_settle_time_and_memory_pressure_withhold_the_slots_beyond_kept_ones(self):
        """Beyond the guaranteed slots kept for a whole-host lane queued ahead, a lighter lane has spare capacity only
        once the Mac has settled for HEAVY_SETTLE_SECONDS since its last admission and while its memory pressure is
        normal, as admission takes such a slot (resources.Admission._extra_refusal, #201)."""
        kept = {**self.IDLE, "kept": "ExampleLibrary gate", "sinceAdmission": 120.0, "settle": 30.0, "memory": 1}
        cases = [
            (kept, None),
            ({**kept, "sinceAdmission": None}, None),
            ({**kept, "sinceAdmission": 30.0}, None),
            ({**kept, "sinceAdmission": 12.7}, f"{self.HELD}, and the CPU of another Mac does not yet show the job "
                                               "admitted 12s ago, within HEAVY_SETTLE_SECONDS=30"),
            ({**kept, "memory": 2}, f"{self.HELD}, and on another Mac memory pressure is level 2 (warning), not 1 (normal)"),
            ({**kept, "memory": 4}, f"{self.HELD}, and on another Mac memory pressure is level 4 (critical), not 1 (normal)"),
            ({**kept, "memory": None}, f"{self.HELD}, and on another Mac memory pressure, which must be level 1 "
                                       "(normal), cannot be read"),
            ({**kept, "memory": "1"}, f"{self.HELD}, and on another Mac memory pressure, which must be level 1 "
                                      "(normal), cannot be read"),
            # The CPU's busy share still comes first, as in admission, after the settle time.
            ({**kept, "memory": 2, "cpuBusy": 80.0}, "another Mac is busy (CPU 80% busy, at or above its HEAVY_BUSY_LIMIT=75%)"),
            # The negative controls: an older toolkit's reading without the keys, and malformed settle readings,
            # withhold nothing by them.
            ({key: value for key, value in kept.items() if key not in ("sinceAdmission", "settle", "memory")}, None),
            ({**kept, "sinceAdmission": 1.0, "settle": None}, None),
            ({**kept, "sinceAdmission": True, "settle": 30.0}, None),
            ({**kept, "sinceAdmission": "1", "settle": 30.0}, None),
        ]
        for reading, expected in cases:
            with self.subTest(reading=reading):
                self.assertEqual(remote.spare(reading, "another Mac"), expected)
        # A guaranteed slot needs neither: without kept slots, an unsettled Mac under pressure still has one spare.
        for need in [{}, {"whole_host": True}, {"exclusive": True}]:
            with self.subTest(need=need):
                self.assertIsNone(remote.spare({**kept, "kept": None, "sinceAdmission": 1.0, "memory": 4}, "another Mac",
                                               **need))
        # A whole-host or exclusive lane behind the kept slots still says it waits its turn.
        self.assertEqual(remote.spare({**kept, "memory": 4}, "another Mac", whole_host=True),
                         f"{self.HELD}, which the lane would wait behind")

    def test_this_macs_reading_does_not_count_the_works_own_place(self):
        """A whole-host lane that waits here keeps its place in this Mac's queue between offers (resources.Place);
        queuekeeper's reading of this Mac for it does not count that place as a request queued ahead of it."""
        offered = remote.Offer("gate", "", lambda host, sent: 0, whole_host=True)
        # A busy guaranteed slot there, which a whole-host lane needs free, so that choose reads this Mac.
        loaded = {**self.IDLE, "busy": [0], "screen": None}
        with patch.object(remote, "capacity_there", return_value=loaded), \
                patch.object(remote.offload_host, "capacity", return_value={**self.IDLE, "screen": None}) as here:
            self.assertIsNotNone(farm_fixture.choice(offered))
            here.assert_called_once_with(own=None, before=offered.started)
            here.reset_mock()
            offered.place = resources.Place()
            farm_fixture.choice(offered)
            here.assert_called_once_with(own=offered.place.identity, before=offered.started)
        # Its admission here hands it the place it keeps.
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
                "HEAVY_SLOT_DIR": directory, "QUEUEKEEPER_GATE_LOCK_FILE": str(Path(directory) / "gate"), "HEAVY_SLOTS": "1",
                "HEAVY_SLOTS_MAX": "1"}), contextlib.ExitStack() as stack:
            os.environ.pop(resources.TOKEN, None)
            offered.place = None
            with patch.object(cli, "screen_wait", return_value=None), contextlib.redirect_stderr(StringIO()):
                cli.admitted_here(stack, "gate", "gate", 0, offered=offered, once=True, whole_host=True)
            self.assertIsInstance(offered.place, resources.Place)


class KeptResultsPruneTests(unittest.TestCase):
    """The rule by which qk disk reclaims the lane results kept by commit beside the receipts (#218), by state alone
    (historical issue 571)."""
    PASSED = {"exitStatus": 0, "outcome": "passed", "stopped": False}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base, self.order = Path(self.temp.name) / "store", itertools.count(1)
        results = Path(self.temp.name) / "results"
        (results / "suites").mkdir(parents=True)
        (results / "suites/shard.log").write_text("passed after 0.7 seconds\n")
        self.results = results
        ended = subprocess.Popen([sys.executable, "-c", ""])
        ended.wait()
        self.ended = ended.pid

    def kept(self, commit, lane="gate", result=PASSED, writer=None, results=True):
        """Keep a run as the process writer, an ended one by default, later than every run kept before it."""
        with patch.object(remote.os, "getpid", return_value=writer or self.ended):
            remote.keep(self.base / commit, lane, {"lane": lane, "commit": commit, "result": result},
                        self.results if results else None)
        stamp = 1_000_000 + next(self.order)
        os.utime(self.base / commit / f"{lane}.json", (stamp, stamp))
        return self.base / commit / f"{lane}.results"

    def test_a_passing_runs_results_go_once_a_later_commit_keeps_the_lanes_and_its_writer_ended(self):
        old = self.kept("c1")
        check = self.kept("c2", "check")
        # Another lane's later results do not count, so the gate's only results stay.
        self.assertEqual(remote.results_past_rule(self.base), [])
        newest = self.kept("c3")
        self.assertEqual(remote.results_past_rule(self.base), [old])
        # Listing them removes nothing.
        self.assertTrue(old.exists())
        self.assertEqual(remote.prune_results(self.base), [old])
        self.assertEqual([old.exists(), check.exists(), newest.exists()], [False, True, True])
        # Every receipt stays, still naming its results.
        self.assertEqual(json.loads((old.parent / "gate.json").read_text())["keptResults"], "gate.results")
        self.assertEqual(remote.prune_results(self.base), [])

    def test_pruned_runs_counts_the_runs_whose_kept_results_are_gone(self):
        self.assertEqual(remote.pruned_runs(self.base, "gate"), 0)
        self.kept("c1")
        self.kept("c1")  # a rerun: the first becomes attempt 1
        self.kept("c2", results=False)  # a run that kept no results has none to lose
        self.kept("c3", "check")
        self.kept("c4")
        self.assertEqual(remote.pruned_runs(self.base, "gate"), 0)
        failed = self.kept("c5", result={"exitStatus": 1, "outcome": "failed"})
        self.kept("c6")
        self.assertEqual(len(remote.prune_results(self.base)), 3)
        # The two passing runs at c1 and the one at c4 are gone; the failed run's results, c6's and another lane's stay.
        self.assertEqual(remote.pruned_runs(self.base, "gate"), 3)
        self.assertEqual(remote.pruned_runs(self.base, "check"), 0)
        self.assertTrue(failed.exists())
        # A receipt that cannot be read counts for nothing.
        (self.base / "c4" / "gate.json").write_text("[")
        self.assertEqual(remote.pruned_runs(self.base, "gate"), 2)

    def test_results_stay_while_the_process_that_kept_them_lives(self):
        old = self.kept("c1", writer=os.getpid())
        self.kept("c2")
        self.assertEqual(json.loads((old.parent / "gate.json").read_text())["keptByProcess"], os.getpid())
        self.assertEqual(remote.prune_results(self.base), [])
        self.assertTrue(old.exists())
        with patch.object(remote.lane_wait, "alive", return_value=False):
            self.assertEqual(remote.prune_results(self.base), [old])

    def test_a_failed_unmeasured_or_unreadable_runs_results_stay(self):
        stay = {"failed": {"exitStatus": 1, "outcome": "failed"},
                "unmeasured": {"exitStatus": 3, "outcome": "unmeasured"},
                "stopped": {**self.PASSED, "stopped": True},
                "judged": {**self.PASSED, "receipt": {"outcome": "failed"}}}
        folders = [self.kept(commit, result=result) for commit, result in stay.items()]
        # One kept with no process named, and one whose receipt cannot be read.
        for commit, text in [("unnamed", json.dumps({"result": self.PASSED})), ("unreadable", "{")]:
            folders.append(self.kept(commit))
            receipt = self.base / commit / "gate.json"
            stamp = receipt.stat().st_mtime
            receipt.write_text(text)
            os.utime(receipt, (stamp, stamp))
        self.kept("newest")
        self.assertEqual(remote.prune_results(self.base), [])
        self.assertTrue(all(folder.exists() for folder in folders))

    def test_each_run_at_an_older_commit_is_judged_by_itself(self):
        self.kept("c1", result={"exitStatus": 1, "outcome": "failed"})
        self.kept("c1")
        latest = self.kept("c1")
        only = self.kept("c2")
        self.kept("c2")
        newest = self.kept("c3")
        self.kept("c3")
        attempts = self.base / "c1/gate.attempts"
        self.assertEqual(sorted(remote.prune_results(self.base)),
                         sorted([attempts / "2/results", latest, self.base / "c2/gate.attempts/1/results", only]))
        # The failed attempt keeps its number, and every attempt its receipt.
        self.assertEqual([number for number, _ in remote.kept_runs(attempts)], [1])
        self.assertTrue((attempts / "2/receipt.json").is_file())
        # A commit with no results left is no longer listed; the latest commit keeps every attempt.
        self.assertEqual(remote.all_kept_results(self.base)["gate"], [newest, attempts])
        self.assertEqual([number for number, _ in remote.kept_runs(newest)], [1, 2])

    def test_a_later_commit_that_kept_no_results_removes_none(self):
        old = self.kept("c1")
        self.kept("c2", results=False)
        self.assertEqual(remote.all_kept_results(self.base)["gate"], [old])
        self.assertEqual(remote.prune_results(self.base), [])
        self.assertTrue(old.exists())

    def test_a_store_with_no_kept_results_prunes_nothing(self):
        self.assertEqual(remote.results_past_rule(self.base), [])
        self.kept("c1", results=False)
        self.assertEqual(remote.all_kept_results(self.base), {})
        self.assertEqual(remote.prune_results(self.base), [])
        self.assertTrue((self.base / "c1/gate.json").exists())


class AdmissionRecoveryThereTests(unittest.TestCase):
    """Recovery reaches the remote launcher through the existing login-shell transport (#145)."""

    def test_remote_launcher_uses_a_configured_path_with_spaces(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "shared checkouts"
            launcher = root / "queuekeeper/bin/qk"
            launcher.parent.mkdir(parents=True)
            launcher.write_text('import json, sys\nprint(json.dumps(sys.argv[1:]))\n')
            def run(_host, script, **_options):
                return subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True,
                                      env={**os.environ, offload_host.CHECKOUTS_VARIABLE: str(root)})
            with patch.object(remote, "ssh", side_effect=run), contextlib.redirect_stdout(StringIO()) as output:
                self.assertEqual(remote.toolkit_qk("worker", ["devices", "status"], project=True), 0)
            self.assertEqual(json.loads(output.getvalue()), ["--project", str(root / "queuekeeper"), "devices", "status"])

    def test_listing_and_recovery_use_the_remote_login_shell_and_preserve_the_verdict(self):
        for owner, status in [(None, 0), ("56766", 1), ("a" * 32, 0), ("value; echo unsafe", 2)]:
            with self.subTest(owner=owner), \
                    patch.object(remote.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], status, stdout="remote listing or refusal\n", stderr="remote diagnostic\n")) as run, \
                    contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error, \
                    patch.object(resources, "recover", side_effect=AssertionError("local recovery")):
                arguments = ["admissions", "recover", "--host", "worker"] + ([] if owner is None else [owner])
                self.assertEqual(cli.main(arguments), status)
                self.assertEqual(output.getvalue(), "remote listing or refusal\n")
                self.assertEqual(error.getvalue(), "remote diagnostic\n")
                command = run.call_args.args[0]
                self.assertIn("BatchMode=yes", command)
                self.assertEqual(command[-2], "worker")
                script = ('case "${QUEUEKEEPER_CHECKOUTS_DIR:-$HOME/Development}" in /*) ;; '
                          '*) echo "QUEUEKEEPER_CHECKOUTS_DIR must be absolute" >&2; exit 1 ;; esac; '
                          'python3 "${QUEUEKEEPER_CHECKOUTS_DIR:-$HOME/Development}/queuekeeper"/bin/qk admissions recover')
                if owner is not None: script += " " + shlex.quote(owner)
                self.assertEqual(command[-1], remote.login(script))
                options = run.call_args.kwargs
                self.assertEqual(options["stdin"], subprocess.DEVNULL)
                self.assertEqual(options["timeout"], remote.CENSUS_TIMEOUT)

    def test_a_failed_connection_does_not_recover_locally(self):
        for failure in [OSError("no ssh"), subprocess.TimeoutExpired("ssh", 60)]:
            with self.subTest(failure=failure), patch.object(remote, "ssh", side_effect=failure), \
                    patch.object(resources, "recover", side_effect=AssertionError("local recovery")), \
                    contextlib.redirect_stderr(StringIO()) as error:
                self.assertEqual(cli.main(["admissions", "recover", "--host", "worker"]), 2)
                self.assertIn("queuekeeper:", error.getvalue())

    def test_without_a_host_recovery_stays_local(self):
        with patch.object(resources, "recover", return_value=1) as recover, \
                patch.object(remote, "ssh", side_effect=AssertionError("asked remote host")):
            self.assertEqual(cli.main(["admissions", "recover", "56766"]), 1)
            recover.assert_called_once_with("56766")


class AdmissionLogThereTests(unittest.TestCase):
    """Another Mac's admission log, which `qk admissions usage` fetches over ssh as capacity_there asks."""

    def test_the_farm_mac_sends_its_lines_from_a_time_and_this_mac_reads_them(self):
        line = lambda moment, identity: json.dumps({"time": moment, "event": "admitted", "identity": identity, "pid": 1,
                                                    "kind": "heavy", "label": "Alpha gate", "slots": [0], "waited": 0})
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HEAVY_SLOT_DIR": directory}):
            # Both generations, oldest first; a line too old is left out, and one without a readable time is
            # passed on for this Mac to count as unreadable.
            Path(directory, "admissions.1.jsonl").write_text(line("2026-11-06T08:00:00+00:00", "old") + "\n"
                                                             + line("2026-11-06T09:30:00+00:00", "a") + "\n")
            Path(directory, "admissions.jsonl").write_text(line("2026-11-06T10:00:00+00:00", "b") + "\nnot json\n")
            since = datetime(2026, 11, 6, 9, tzinfo=timezone.utc)
            sent = offload_host.admission_log(since.timestamp())
        self.assertEqual([json.loads(each)["identity"] if each != "not json" else each for each in sent["lines"]],
                         ["a", "b", "not json"])
        with patch.object(remote, "ask", return_value=sent) as asked:
            entries = remote.admission_log_there("worker", since)
        self.assertEqual(asked.call_args.args, ("worker", {"admissionLog": since.timestamp()}))
        self.assertEqual([entry["identity"] for entry in entries], ["a", "b"])
        # The negative control: an answer without lines, from an older toolkit or a failure there, is unavailable.
        for answer in [{"error": "no log"}, None, {"lines": "x"}]:
            with self.subTest(answer=answer), patch.object(remote, "ask", return_value=answer), \
                    self.assertRaisesRegex(remote.Unavailable, "worker did not send its admission log"):
                remote.admission_log_there("worker", since)


class AdmissionsThereTests(unittest.TestCase):
    """Another Mac's `qk admissions now` reading: one bounded ssh request, and unknown when it fails (#342)."""

    def run_with(self, outcome):
        calls = []
        def run(command, **options):
            calls.append((command, options))
            if isinstance(outcome, BaseException): raise outcome
            return outcome(command) if callable(outcome) else outcome
        with patch.object(remote.subprocess, "run", side_effect=run), patch.object(remote, "rediscover") as searched:
            try: return remote.admissions_there("worker", budget=7), calls
            finally: searched.assert_not_called()

    def test_a_valid_reading_comes_back_from_one_bounded_request(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HEAVY_SLOT_DIR": directory}):
            reading = offload_host.answer({"admissionsNow": offload_host.NOW_SCHEMA})
        self.assertEqual((reading["state"], reading["holders"], reading["waiters"]), ("observed", [], []))
        def there(command):
            # What runs there is offload_host itself, asked for its reading, in the login shell.
            self.assertIn('{"admissionsNow": 1}', command[-1])
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(reading) + "\n", stderr="")
        found, calls = self.run_with(there)
        self.assertEqual(found, reading)
        (command, options), = calls
        self.assertEqual(options["timeout"], 7)
        self.assertIn("ConnectTimeout=7", command)
        self.assertNotIn(f"ConnectTimeout={remote.CONNECT_TIMEOUT}", command)
        self.assertIn("BatchMode=yes", command)
        self.assertIn("worker", command)
        self.assertEqual(options["stdin"], subprocess.DEVNULL)

    def test_unreachable_slow_and_malformed_farm_macs_raise_unavailable(self):
        reply = lambda code, out="", err="": lambda command: subprocess.CompletedProcess(command, code, stdout=out, stderr=err)
        cases = [(subprocess.TimeoutExpired("ssh", 7), remote.Unreachable, "did not answer in 7s"),
                 (reply(255, err="ssh: connect to host worker port 22: Host is down"), remote.Unreachable, "Host is down"),
                 (reply(0, out="not json"), remote.Unavailable, "did not report its admissions"),
                 (reply(0, out=json.dumps({"schemaVersion": 2, "state": "observed", "reasons": []})), remote.Unavailable,
                  "did not report"),
                 (reply(0, out=json.dumps({"error": "this Mac's toolkit reads admissionsNow version 1"})),
                  remote.Unavailable, "reads admissionsNow version"),
                 (reply(0, out="x" * (remote.ADMISSIONS_BYTES + 1)), remote.Unavailable, "more than a reading's")]
        for outcome, kind, words in cases:
            with self.subTest(words=words), self.assertRaisesRegex(kind, words):
                self.run_with(outcome)
        # An older toolkit there answers the version it does not read with an error, which offload_host gives.
        self.assertIn("error", offload_host.answer({"admissionsNow": 2}))

    def test_this_macs_reading_stands_when_the_farm_mac_is_unreachable(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HEAVY_SLOT_DIR": directory}), \
                patch.object(remote.subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh", 7)):
            found = resources.admissions_now(macs=lambda: [farm_fixture.mac("worker")])
        here, there = found["hosts"]
        self.assertEqual((here["role"], here["state"], here["waiters"]), ("here", "observed", []))
        self.assertEqual((there["name"], there["state"], there["holders"], there["waiters"]),
                         ("worker", "unknown", None, None))


class DispatchResultsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name) / "remote"

    def test_dropped_environment_needs_a_work_receipt_and_omits_the_xcode_selection_sent_in_the_plan(self):
        variable = "PROJECT_SIM_RUNTIME"
        developer = "/Applications/Xcode.app/Contents/Developer"
        config = {"lanes": {"wrapper": {"command": ["./wrapper"],
                                       "environmentInputs": [variable, "DEVELOPER_DIR"]}}}
        with patch.dict(os.environ, {variable: "runtime", "DEVELOPER_DIR": developer}):
            receipt = {"outcome": "passed"}
            matches = [{"environment": {"DEVELOPER_DIR": developer}}]
            self.assertEqual(remote.dropped_environment(config, "wrapper", {"stage": "work", "receipt": receipt},
                                                         matches), [variable])
            self.assertEqual(remote.dropped_environment(config, "wrapper", {"stage": "work", "receipt": receipt}),
                             ["DEVELOPER_DIR", variable])
            early = ({"stage": "provision", "receipt": receipt}, {"stage": "work"},
                     {"stage": "work", "receipt": {"outcome": "not-started"}})
            for result in early:
                with self.subTest(result=result):
                    self.assertEqual(remote.dropped_environment(config, "wrapper", result, matches), [])

    def staged(self, label):
        staging = self.base / f".admit.{label}"
        staging.mkdir(parents=True)
        (staging / "output.log").write_text(f"ran {label}\n")
        return staging

    def test_dispatches_of_one_name_file_their_results_in_turn_and_each_keeps_its_own(self):
        inside, release, copying = threading.Event(), threading.Event(), shutil.copytree

        def copy(source, destination, **options):
            # The first dispatch to copy its results holds there, inside the lock, until released.
            if not inside.is_set():
                inside.set()
                release.wait(stretched(30))
            return copying(source, destination, **options)
        filed = {}
        filing = lambda label: filed.__setitem__(label, remote.file_results(
            self.base, "admit", f"20261029T120000Z-{label}", self.staged(label), {"run": label}))
        with patch.object(remote.shutil, "copytree", side_effect=copy):
            first = threading.Thread(target=filing, args=("first",))
            first.start()
            self.assertTrue(inside.wait(stretched(30)))
            second = threading.Thread(target=filing, args=("second",))
            second.start()
            time.sleep(0.5)
            # The second waits for the first, whose results are not yet the latest. Fixed: a window in which
            # nothing may happen, which load can only make pass.
            self.assertTrue(second.is_alive())
            self.assertNotIn("second", filed)
            self.assertFalse((self.base / "admit").exists())
            release.set()
            for thread in (first, second): thread.join(stretched(30))
        for label in ("first", "second"):
            self.assertEqual((filed[label] / "output.log").read_text(), f"ran {label}\n")
            self.assertEqual(json.loads((filed[label] / "source.json").read_text()), {"run": label})
        self.assertEqual((self.base / "admit/output.log").read_text(), "ran second\n")
        self.assertEqual(sorted(path.name for path in self.base.iterdir()),
                         sorted([remote.DISPATCHES, ".admit.lock", "admit"]))
        # A record of a dispatch that ran nothing leaves the latest as it was.
        record = remote.file_results(self.base, "admit", "20261029T120001Z-third", receipt={"run": "third"}, latest=False)
        self.assertEqual(json.loads((record / "source.json").read_text()), {"run": "third"})
        self.assertEqual((self.base / "admit/output.log").read_text(), "ran second\n")

    def filed(self, stamp, result, latest=True, live=()):
        """A dispatch of admit named for stamp and process 100, filed with a receipt whose result is result (none
        when it is None) while the processes live still run; its directory."""
        receipt = None if result is None else {"lane": "admit", "result": result}
        with patch.object(remote.lane_wait, "alive", side_effect=lambda pid: pid in live):
            return remote.file_results(self.base, "admit", stamp, None if not latest else self.staged(stamp),
                                       receipt, latest=latest)

    def kept(self):
        return sorted(path.name for path in (self.base / remote.DISPATCHES / "admit").iterdir())

    def test_a_passing_dispatch_goes_once_a_later_one_files_and_a_failed_one_stays_until_the_worktree_goes(self):
        passing = {"exitStatus": 0, "receipt": {"outcome": "passed"}}
        failures = {"failed": {"exitStatus": 1, "receipt": {"outcome": "failed"}},
                    "unmeasured": {"exitStatus": lane_results.UNMEASURED, "receipt": {"outcome": "unmeasured"}},
                    "stopped": {"exitStatus": 0, "stopped": True},
                    "judged": {"exitStatus": 0, "receipt": {"outcome": "failed", "error": "ran fewer tests"}},
                    "provision": {"exitStatus": 0, "stage": "provision"}}
        with contextlib.redirect_stderr(StringIO()) as error:
            first = self.filed("20261029T120000Z-100", passing)
            for number, result in enumerate(failures.values(), start=1):
                self.filed(f"20261029T12000{number}Z-100", result)
            self.filed("20261029T120006Z-100", None)  # lost: its log, and no receipt
            self.filed("20261029T120007Z-100", passing)
            # A record of a dispatch that ran nothing is no later result: the pass before it stays.
            self.filed("20261029T120008Z-100", {"exitStatus": 1}, latest=False)
            self.assertIn("20261029T120007Z-100", self.kept())
            self.filed("20261029T120009Z-100", passing)
        self.assertEqual(self.kept(), [f"20261029T12000{number}Z-100" for number in (1, 2, 3, 4, 5, 6, 8, 9)])
        self.assertIn(f"remote: removed {first}: it passed, and 20261029T120001Z-100 has filed its results since",
                      error.getvalue())
        self.assertIn("removed " + str(first.with_name("20261029T120007Z-100")), error.getvalue())
        self.assertEqual(error.getvalue().count("remote: removed"), 2)
        # The latest is the newest filed, whatever became of the others.
        self.assertEqual((self.base / "admit/output.log").read_text(), "ran 20261029T120009Z-100\n")

    def test_a_passing_dispatch_stays_while_the_process_that_sent_it_runs(self):
        # Overlapping dispatches of one lane: the older passes and files while the newer runs, then the newer files
        # while the older's process still reads its own (lane_report); it goes at the next filing after that process.
        passing = {"exitStatus": 0, "receipt": {"outcome": "passed"}}
        with contextlib.redirect_stderr(StringIO()):
            self.filed("20261029T120000Z-101", passing, live={101, 102})
            self.filed("20261029T120001Z-102", passing, live={101, 102})
            self.assertEqual(self.kept(), ["20261029T120000Z-101", "20261029T120001Z-102"])
            # The newer, filed second, is the latest; the older, its process ended, goes when a third files.
            self.filed("20261029T120002Z-103", {"exitStatus": 1}, live={103})
        self.assertEqual(self.kept(), ["20261029T120002Z-103"])
        # A name that says no process, or a receipt that cannot be read, stays.
        with contextlib.redirect_stderr(StringIO()):
            odd = self.filed("20261029T120003Z-later", passing)
            unread = self.filed("20261029T120004Z-104", passing)
            (unread / "source.json").write_text("{")
            self.filed("20261029T120005Z-105", passing)
        self.assertEqual(self.kept(), ["20261029T120002Z-103", odd.name, unread.name, "20261029T120005Z-105"])

    def test_selected_dispatches_keep_receipts_and_returned_results_until_released(self):
        root = Path(self.temp.name) / "project"
        self.base = root / ".build/queuekeeper/remote"
        passing = {"exitStatus": 0, "receipt": {"outcome": "passed"}}
        with contextlib.redirect_stderr(StringIO()) as error:
            with patch.dict(os.environ, {remote.PRESERVE_RESULTS_VARIABLE: "1"}):
                first = self.filed("20261029T120000Z-101", passing)
                (first / "results").mkdir()
                (first / "results/evidence.json").write_text('{"tests": 15}\n')
                second = self.filed("20261029T120001Z-102", passing)
            ordinary = self.filed("20261029T120002Z-103", passing)
            self.filed("20261029T120003Z-104", passing)
        self.assertFalse(ordinary.exists())
        self.assertEqual(json.loads((first / "source.json").read_text())["result"], passing)
        self.assertEqual((first / "results/evidence.json").read_text(), '{"tests": 15}\n')
        self.assertTrue((second / "source.json").is_file())
        self.assertIn(f"qk remote release-results admit {first.name}", error.getvalue())
        arguments = ["--project", str(root), "remote", "release-results", "admit", first.name]
        with contextlib.redirect_stdout(StringIO()) as said:
            self.assertEqual(cli.main(arguments), 0)
            self.assertEqual(cli.main(arguments), 0)
        self.assertIn("ordinary state-based cleanup", said.getvalue())
        self.assertTrue(first.exists())  # Releasing preservation does not delete evidence.
        self.assertFalse((first / remote.PRESERVE_RESULTS).exists())
        with contextlib.redirect_stderr(StringIO()):
            self.filed("20261029T120004Z-105", passing)
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        self.assertEqual((self.base / "admit/output.log").read_text(), "ran 20261029T120004Z-105\n")

    def test_preservation_is_marked_before_overlapping_dispatches_publish_and_prune(self):
        inside, release, second_started = threading.Event(), threading.Event(), threading.Event()
        copying = shutil.copytree
        passing = {"result": {"exitStatus": 0, "receipt": {"outcome": "passed"}}}

        def copy(source, destination, **options):
            if source.name == "20261029T120000Z-101":
                self.assertTrue((source / remote.PRESERVE_RESULTS).is_file())
                inside.set()
                self.assertTrue(release.wait(stretched(30)))
            return copying(source, destination, **options)

        def file_second():
            second_started.set()
            return remote.file_results(self.base, "admit", "20261029T120001Z-102", self.staged("second"),
                                       passing, preserve=False)

        with patch.object(remote.shutil, "copytree", side_effect=copy), \
                patch.object(remote.lane_wait, "alive", return_value=False), \
                contextlib.redirect_stderr(StringIO()), ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(remote.file_results, self.base, "admit", "20261029T120000Z-101",
                                    self.staged("first"), passing, preserve=True)
            try:
                self.assertTrue(inside.wait(stretched(30)))
                second = executor.submit(file_second)
                self.assertTrue(second_started.wait(stretched(30)))
            finally:
                release.set()
            first, second = first.result(stretched(30)), second.result(stretched(30))
        self.assertEqual((first / "output.log").read_text(), "ran first\n")
        self.assertEqual(json.loads((first / "source.json").read_text()), passing)
        self.assertEqual((second / "output.log").read_text(), "ran second\n")
        self.assertFalse((second / remote.PRESERVE_RESULTS).exists())
        self.assertEqual((self.base / "admit/output.log").read_text(), "ran second\n")

    def test_a_sender_lost_just_after_filing_a_returned_receipt_leaves_selected_evidence_preserved(self):
        passing = {"exitStatus": 0, "receipt": {"outcome": "passed"}}
        staging = self.staged("interrupted")
        (staging / "source.json").write_text(json.dumps({"result": passing}))
        rename = Path.rename

        def interrupted(source, destination):
            result = rename(source, destination)
            if source == staging: raise RuntimeError("sender ended after rename")
            return result

        with patch.object(Path, "rename", new=interrupted), self.assertRaisesRegex(RuntimeError, "sender ended"):
            remote.file_results(self.base, "admit", "20261029T120000Z-101", staging, preserve=True)
        own = self.base / remote.DISPATCHES / "admit/20261029T120000Z-101"
        with contextlib.redirect_stderr(StringIO()):
            self.filed("20261029T120001Z-102", passing)
        self.assertEqual(json.loads((own / "source.json").read_text()), {"result": passing})
        self.assertEqual((own / "output.log").read_text(), "ran interrupted\n")

    def test_preservation_validates_the_caller_setting_before_sending_any_work(self):
        for value, expected in [("0", False), ("1", True)]:
            with self.subTest(value=value), patch.dict(os.environ, {remote.PRESERVE_RESULTS_VARIABLE: value}):
                self.assertIs(remote.preserve_results(), expected)
        for value in ("", "true", "yes", "2"):
            with self.subTest(value=value), patch.dict(os.environ, {remote.PRESERVE_RESULTS_VARIABLE: value}), \
                    patch.object(remote, "git", side_effect=AssertionError("prepared a commit")), \
                    patch.object(remote, "ssh", side_effect=AssertionError("contacted another Mac")):
                with self.assertRaisesRegex(ValueError, "must be 0 or 1"):
                    remote.execute(Path(self.temp.name), {}, "fake", ["true"])

    def test_release_rejects_other_paths_and_does_not_follow_a_dispatch_link(self):
        root = Path(self.temp.name) / "project"
        base = root / ".build/queuekeeper/remote"
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        marker = outside / remote.PRESERVE_RESULTS
        marker.touch()
        runs = base / remote.DISPATCHES / "admit"
        runs.mkdir(parents=True)
        (runs / "linked").symlink_to(outside, target_is_directory=True)
        for lane, dispatch in [("../outside", "one"), ("admit", "../outside"), ("admit", "."),
                               ("admit", "linked"), ("admit", "missing")]:
            with self.subTest(lane=lane, dispatch=dispatch), self.assertRaises(ValueError):
                remote.release_results(root, lane, dispatch)
        self.assertTrue(marker.is_file())

    def test_two_dispatches_in_one_second_of_one_process_each_keep_their_own(self):
        with contextlib.redirect_stderr(StringIO()):
            first = remote.file_results(self.base, "admit", "20261029T130000Z-1", self.staged("a"))
            second = remote.file_results(self.base, "admit", "20261029T130000Z-1", self.staged("b"))
        self.assertNotEqual(first, second)
        self.assertEqual((second / "output.log").read_text(), "ran b\n")


class PushRecordTests(unittest.TestCase):
    def test_a_push_record_reads_each_phase_and_what_git_reports(self):
        lines = [(0.035, "Enumerating objects: 3, done."), (0.035, "Counting objects: 100% (3/3), done."),
                 (0.036, "Writing objects:  33% (1/3)"),
                 (0.470, "Writing objects: 100% (3/3), 24.01 MiB | 55.24 MiB/s, done."),
                 (0.470, "Total 3 (delta 0), reused 0 (delta 0), pack-reused 0 (from 0)"),
                 (0.954, "To fake:Development/build-host/repositories/source.git"),
                 (0.954, " * [new reference]   19ddd2a5 -> refs/queuekeeper/hosts/19ddd2a5")]
        found = remote.pushed(lines)
        self.assertEqual(found["phases"], {"connect": 0.035, "pack": 0.001, "transfer": 0.434, "receiver": 0.484})
        self.assertEqual((found["objects"], found["reused"], found["written"], found["bytes"]),
                         (3, 0, "24.01 MiB", round(24.01 * (1 << 20))))
        self.assertEqual((found["said"], found["negotiationFailed"]), ([], False))
        # A push that found the commit there writes no pack; one whose negotiation failed says so.
        found = remote.pushed([(0.026, "Everything up-to-date")])
        self.assertEqual((found["phases"], found["said"]), ({}, ["Everything up-to-date"]))
        self.assertNotIn("bytes", found)
        said = ["warning: --negotiate-only requires protocol v2", "fatal: the remote end hung up unexpectedly",
                "warning: push negotiation failed; proceeding anyway with push"]
        found = remote.pushed([(0.01 * index, line) for index, line in enumerate(said)]
                              + [(0.05, "Writing objects: 100% (6/6), 282 bytes | 282.00 KiB/s, done."),
                                 (0.05, "Total 6 (delta 0), reused 0 (delta 0)")])
        self.assertEqual((found["said"], found["negotiationFailed"], found["bytes"]), (said, True, 282))
        # The phases stop at the first mark the lines lack: a push cut off while it wrote.
        found = remote.pushed([(0.03, "Enumerating objects: 3, done."), (0.04, "Writing objects:  33% (1/3)")])
        self.assertEqual(found["phases"], {"connect": 0.03, "pack": 0.01})


if __name__ == "__main__":
    unittest.main()


# Another Mac's Homebrew, in a prefix of its own: it records what it installs, links a python3
# when python is installed, and answers `brew info --json=v2` from those records.
FAKE_BREW = """#!/bin/sh
prefix=$(cd "$(dirname "$0")/.." && pwd)
case "$1" in
    shellenv) echo "export PATH=\\"$prefix/bin:\\$PATH\\"" ;;
    --prefix) echo "$prefix" ;;
    install)
        shift
        echo "$*" >> "$prefix/installs.log"
        for formula in "$@"; do
            echo '{"formulae": [{"installed": [{"version": "1"}]}]}' > "$prefix/installed-$formula"
            if [ "$formula" = python ]; then ln -sf "$FAKE_PYTHON" "$prefix/bin/python3"; fi
        done ;;
    info)
        if [ -e "$prefix/installed-$3" ]; then cat "$prefix/installed-$3"
        else echo '{"formulae": [{"installed": []}]}'; fi ;;
    *) exit 1 ;;
esac
"""
# ssh to another Mac whose PATH holds only the system's tools, as a fresh Mac's does, so this
# Mac's own Homebrew is never reached.
SETUP_SSH = FAKE_SSH.replace('HOME="$FAKE_HOME"', 'PATH="$FAKE_PATH" HOME="$FAKE_HOME"')
# A login shell that reads ~/.zprofile, as zsh's does.
PROFILE_SHELL = """#!/bin/sh
if [ "$1" = -l ]; then shift; if [ -f "$HOME/.zprofile" ]; then . "$HOME/.zprofile"; fi; fi
exec /bin/sh "$@"
"""


class RemoteSetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.home = base / "second-mac-home"
        self.home.mkdir()
        tools = base / "bin"
        tools.mkdir()
        for name, text in [("ssh", SETUP_SSH), ("login-shell", PROFILE_SHELL)]:
            (tools / name).write_text(text)
            host_isolation.executable(tools / name)
        self.prefix = base / "homebrew"
        self.brew = self.prefix / "bin/brew"
        self.local_prefix = base / "local-homebrew"
        self.install_homebrew(self.local_prefix / "bin/brew")
        self.project = base / "example"
        self.project.mkdir()
        (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example"}))
        self.environment = patch.dict(os.environ, {
            "PATH": f"{self.local_prefix}/bin:{tools}:{os.environ['PATH']}", "FAKE_HOME": str(self.home),
            "FAKE_SHELL": str(tools / "login-shell"), "FAKE_PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "FAKE_PYTHON": sys.executable})
        self.environment.start()
        self.patches = [patch.object(remote, "BREW", [str(self.brew)]),
                        patch.object(plugins, "REMOTE_SETUP_CHECKS", [])]
        for item in self.patches: item.start()

    def tearDown(self):
        for item in self.patches: item.stop()
        self.environment.stop()
        self.temp.cleanup()

    def install_homebrew(self, brew=None):
        brew = brew or self.brew
        brew.parent.mkdir(parents=True)
        brew.write_text(FAKE_BREW)
        host_isolation.executable(brew)

    def formula_inventory(self, prefix, **versions):
        for formula, installed in versions.items():
            (prefix / f"installed-{formula}").write_text(json.dumps({
                "formulae": [{"installed": [{"version": version} for version in installed]}]}))

    def setup_version_checks(self):
        self.install_homebrew()
        self.brew.with_name("python3").symlink_to(sys.executable)
        self.formula_inventory(self.prefix, **dict.fromkeys(remote.SETUP_FORMULAE, ["1"]))
        self.profile = self.home / ".zprofile"
        self.profile.write_text(f'eval "$({self.brew} shellenv)"\n')

    def qk(self, *arguments):
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            status = cli.main(["--project", str(self.project), "remote", "setup", "--host", "fake", *arguments])
        return status, output.getvalue(), error.getvalue()

    def installs(self):
        log = self.prefix / "installs.log"
        return log.read_text().splitlines() if log.exists() else []

    def test_reviewed_script_and_python_check_share_a_pinned_toolchain_across_retries(self):
        # Exercise the sender, login shell, staged receiver and provider together. The
        # test admission already owns a slot. Stand in for the remote admission only.
        checkout = self.home / "Development" / "queuekeeper"
        (checkout / "bin").mkdir(parents=True)
        (checkout / "bin" / "qk").write_text(
            "import os, sys\n"
            "assert sys.argv[3:6] == ['admit', '--here', '--exclusive']\n"
            "command = sys.argv[sys.argv.index('--') + 1:]\n"
            "os.execv(command[0], command)\n")
        tools = self.home / "bin"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        os.environ.update(FAKE_PATH=f"{tools}:/usr/bin:/bin", FAKE_SLOTS=str(self.home / "slots"),
                          QUEUEKEEPER_CHECKOUTS_DIR=str(checkout.parent))
        script = self.project / "prepare demo.sh"
        marker = self.home / "prepared"
        host_isolation.executable(script, '#!/bin/sh\necho reviewed >> "$HOME/prepared"\n')
        declaration = {"schemaVersion": 1, "name": "Example", "toolchains": {"demo": {"tools": {
            "stdlib": {"verify": {"python": "python3", "imports": ["json", "xml.etree"]}},
            "demo": {"provider": "script", "script": script.name, "after": ["stdlib"],
                     "verify": {"path": "~/prepared"}}
        }}}}
        (self.project / "queuekeeper.json").write_text(json.dumps(declaration))
        git(self.project, "init", "-q", "-b", "main")
        commit_all(self.project)
        revision = git(self.project, "rev-parse", "HEAD")
        args = ["--toolchain", "demo", "--rev", revision, "--json"]
        status, output, error = self.qk("--plan", *args)
        self.assertEqual(status, 0, output + error)
        self.assertEqual(json.loads(output)["revision"], revision)
        self.assertFalse(marker.exists())
        script.write_text('#!/bin/sh\necho newer >> "$HOME/prepared"\n')
        commit_all(self.project)
        for action in ("installed", "already verified"):
            status, output, error = self.qk(*args)
            self.assertEqual(status, 0, output + error)
            report = json.loads(output)
            self.assertEqual(report["revision"], revision)
            self.assertEqual(report["toolchains"]["demo"]["demo"]["action"], action)
            self.assertEqual(marker.read_text(), "reviewed\n")
        self.assertFalse((self.home / ".zprofile").exists())

    def test_a_farm_mac_without_homebrew_is_left_unchanged_and_the_owner_told_to_install_it(self):
        status, output, error = self.qk("numpy")
        self.assertEqual(status, 1)
        self.assertIn("Homebrew is not installed on fake", output)
        self.assertIn("https://brew.sh", output)
        self.assertFalse((self.home / ".zprofile").exists())
        self.assertNotIn("ready", output)

    def test_setup_puts_homebrew_on_the_login_path_installs_and_checks_from_a_new_login_shell(self):
        self.install_homebrew()
        status, output, error = self.qk("numpy", "epubcheck", "--import", "json")
        self.assertEqual(status, 0, output + error)
        self.assertIn("--import is deprecated", error)
        self.assertIn("--toolchain LABEL", error)
        self.assertEqual(self.installs(), [" ".join([*remote.SETUP_FORMULAE, "numpy", "epubcheck"])])
        profile = (self.home / ".zprofile").read_text()
        self.assertEqual(profile.count(f'eval "$({self.brew} shellenv)"'), 1)
        for line in ["ok      Homebrew at", f"ok      python3 is {self.prefix}/bin/python3", "ok      numpy",
                     "ok      epubcheck", "ok      import json", "fake is ready for qk remote"]:
            self.assertIn(line, output)
        self.assertNotIn("numpy: this Mac", output)
        # Again: the PATH line is not written twice, and what is installed stays installed.
        status, output, error = self.qk("numpy", "epubcheck")
        self.assertEqual(status, 0, output + error)
        self.assertEqual((self.home / ".zprofile").read_text(), profile)
        self.assertNotIn("deprecated", error)

    def test_homebrew_after_the_system_on_the_path_is_put_first(self):
        # brew is found, but /usr/bin's python3 comes first.
        self.install_homebrew()
        with patch.dict(os.environ, {"FAKE_PATH": f"/usr/bin:/bin:/usr/sbin:/sbin:{self.prefix}/bin"}):
            status, output, error = self.qk("--check")
            self.assertEqual(status, 1)
            self.assertIn("MISSING Homebrew's python3 first on the login shell's PATH (found /usr/bin/python3)", output)
            status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        self.assertIn("setup: put Homebrew first on the login shell's PATH in ~/.zprofile", output)
        self.assertIn(f"ok      python3 is {self.prefix}/bin/python3", output)

    def test_check_installs_nothing_and_names_what_is_missing(self):
        self.install_homebrew()
        status, output, _ = self.qk("--check", "numpy", "--import", "no_such_module")
        self.assertEqual(status, 1)
        self.assertEqual(self.installs(), [])
        self.assertIn("MISSING Homebrew on the login shell's PATH", output)
        self.assertIn("fake is not ready", output)
        # On the PATH but with nothing installed, every formula and import is named.
        (self.home / ".zprofile").write_text(f'eval "$({self.brew} shellenv)"\n')
        status, output, _ = self.qk("--check", "numpy", "--import", "no_such_module")
        self.assertEqual(status, 1)
        for line in ["MISSING Homebrew's python3 first", "MISSING numpy", "MISSING import no_such_module"]:
            self.assertIn(line, output)

    def test_check_reports_named_formula_versions_and_only_warns_when_they_differ(self):
        self.setup_version_checks()
        profile = self.profile.read_text()
        self.formula_inventory(self.local_prefix, **{"mupdf-tools": ["1.28.2"], "poppler": ["26.04.0", "25.12.0"]})
        self.formula_inventory(self.prefix, **{"mupdf-tools": ["1.28.7"], "poppler": ["25.12.0", "26.04.0"]})
        status, output, error = self.qk("mupdf-tools", "poppler", "--check")
        self.assertEqual(status, 0, output + error)
        self.assertIn("mupdf-tools: this Mac 1.28.2, fake 1.28.7", output)
        self.assertIn("poppler: this Mac 25.12.0, 26.04.0, fake 25.12.0, 26.04.0", output)
        self.assertIn("fake is ready for qk remote", output)
        self.assertNotIn("python: this Mac", output)
        self.assertEqual(error, "setup: warning: mupdf-tools versions differ (this Mac 1.28.2, fake 1.28.7)\n")
        self.assertEqual(self.installs(), [])
        self.assertFalse((self.local_prefix / "installs.log").exists())
        self.assertEqual(self.profile.read_text(), profile)

    def test_check_reports_unavailable_versions_and_preserves_remote_readiness(self):
        self.setup_version_checks()
        self.formula_inventory(self.prefix, qpdf=["12.4.0"])
        status, output, error = self.qk("--check", "qpdf")
        self.assertEqual(status, 0, output + error)
        self.assertIn("qpdf: this Mac unavailable, fake 12.4.0", output)
        self.assertNotIn("versions differ", error)

        self.formula_inventory(self.local_prefix, poppler=["26.04.0"])
        status, output, error = self.qk("--check", "poppler")
        self.assertEqual(status, 1, output + error)
        self.assertIn("MISSING poppler", output)
        self.assertIn("poppler: this Mac 26.04.0, fake unavailable", output)
        self.assertNotIn("versions differ", error)

    def test_the_apple_doctor_registers_with_and_without_the_inventory_hook(self):
        callbacks = ("REMOTE_SETUP_CHECKS", "REQUIRED_COMMANDS", "HOST_FIXES", "DOCTOR", "DOCTOR_WITHOUT_REPAIRS")
        with contextlib.ExitStack() as isolated:
            for name in callbacks:
                isolated.enter_context(patch.object(plugins, name, getattr(plugins, name).copy()))
            isolated.enter_context(patch.object(plugins, "HOST_INVENTORY_CHECKS", []))
            isolated.enter_context(patch.object(plugins, "HOST_INVENTORY_READS", []))
            del plugins.HOST_INVENTORY_CHECKS, plugins.HOST_INVENTORY_READS
            apple_doctor.register()
            self.assertIn(apple_doctor.remote_setup_xcode, plugins.REMOTE_SETUP_CHECKS)

            plugins.HOST_INVENTORY_CHECKS = []
            apple_doctor.register()
            apple_doctor.register()
            self.assertEqual(plugins.HOST_INVENTORY_CHECKS, [apple_doctor.compare_toolchains])
            self.assertFalse(hasattr(plugins, "HOST_INVENTORY_READS"))

            # A core that has the read hook has the plugin read the inventory, which that core no longer reports.
            plugins.HOST_INVENTORY_READS = []
            apple_doctor.register()
            apple_doctor.register()
            self.assertEqual(plugins.HOST_INVENTORY_READS, [apple_doctor.read_inventory])

    def test_the_apple_plugin_checks_the_farm_macs_xcode_at_the_selected_developer_directory(self):
        self.install_homebrew()
        developer = self.project / "Xcode Test.app/Contents/Developer"
        developer.mkdir(parents=True)
        version = developer / "remote-version"
        version.write_text("Xcode 99.0\nBuild version 99A2\n")
        xcrun = self.brew.with_name("xcrun")
        xcrun.write_text('#!/bin/sh\n[ "$*" = "xcodebuild -version" ] && cat "$DEVELOPER_DIR/remote-version"\n')
        host_isolation.executable(xcrun)
        # This project has no platform plugin, even though the sender has an Xcode.
        with patch.object(remote, "developer_directory", return_value=str(developer)) as selected, \
                patch.object(apple_host_hooks, "xcode_at", return_value="Xcode 99.0\nBuild version 99A1") as read:
            status, output, error = self.qk()
            self.assertEqual(status, 0, output + error)
            self.assertNotIn("Xcode", output)
            selected.assert_not_called()
            read.assert_not_called()

            # The Apple plugin reads this Mac's version and sends a probe that needs no remote plugin.
            (self.project / "queuekeeper.json").write_text(json.dumps({
                "schemaVersion": 1, "name": "Example", "plugins": ["queuekeeper_apple"]}))
            loaded = [name for name in plugins.LOADED if name != "queuekeeper_apple"]
            with patch.object(plugins, "LOADED", loaded):
                status, output, error = self.qk("--check")
                self.assertEqual(status, 1, output + error)
                self.assertIn(f"MISSING Xcode 99.0 Build version 99A1 at {developer}, "
                              "as on this Mac (found Xcode 99.0 Build version 99A2)", output)
                version.write_text("Xcode 99.0\nBuild version 99A1\n")
                status, output, error = self.qk("--check")
                self.assertEqual(status, 0, output + error)
                self.assertIn(f"ok      Xcode 99.0 Build version 99A1 at {developer}", output)

    def test_a_plugin_folder_the_farm_mac_lacks_is_named_with_its_clone_and_left_to_the_owner(self):
        # #117: setup checks another Mac's own checkout of each folder a plugin loads from, and clones nothing.
        self.install_homebrew()
        (self.home / ".zprofile").write_text(f'eval "$({self.brew} shellenv)"\n')
        (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", "plugins": [
            {"module": "kit.plugin", "path": "../kit/src"}, {"module": "tools.plugin", "path": "../tools"}]}))
        url = "https://github.com/example/kit.git"
        kit = self.project.parent / "kit"
        kit.mkdir()
        git(kit, "init", "--quiet")
        git(kit, "remote", "add", "origin", url)
        (self.home / "Development/tools/.git").mkdir(parents=True)
        # The plugins themselves are not loaded here: only where they load from is read.
        self.patches.append(patch.object(cli, "load_plugins"))
        self.patches[-1].start()
        status, output, error = self.qk()
        self.assertEqual(status, 1, output + error)
        self.assertIn("ok      checkout tools", output)
        self.assertIn("MISSING checkout kit, which the project's plugin loads from there and which "
                      f"queuekeeper does not create: make it there with git clone {url}", output)
        self.assertIn("fake is not ready", output)
        self.assertFalse((self.home / "Development/kit").exists())
        # A folder that holds only moved evidence is no checkout either, and it says how to make one (#461).
        (self.home / "Development/kit").mkdir()
        (self.home / "Development/kit/evidence.txt").write_text("keep")
        status, output, error = self.qk("--check")
        self.assertEqual(status, 1, output + error)
        self.assertIn("MISSING checkout kit has no .git", output)
        self.assertIn(f"git init -b main; git remote add origin {url}; git fetch origin; git checkout main", output)
        self.assertIn("git remote set-head origin -a", output)
        self.assertIn("`git clone` refuses a folder that is not empty and `git clean -x` would delete", output)
        self.assertEqual((self.home / "Development/kit/evidence.txt").read_text(), "keep")
        # Once the owner has made it, another Mac is ready.
        (self.home / "Development/kit/.git").mkdir()
        status, output, error = self.qk("--check")
        self.assertEqual(status, 0, output + error)
        self.assertIn("ok      checkout kit", output)

    def test_setup_checks_the_configured_checkout_directory(self):
        self.setup_version_checks()
        (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", "plugins": [
            {"module": "kit.plugin", "path": "../kit/src"}]}))
        directory = self.home / "shared checkouts"
        (directory / "kit/.git").mkdir(parents=True)
        (self.home / ".zprofile").write_text(f'eval "$({self.brew} shellenv)"\n'
                                             f'export {offload_host.CHECKOUTS_VARIABLE}={shlex.quote(str(directory))}\n')
        with patch.object(cli, "load_plugins"):
            status, output, error = self.qk("--check")
        self.assertEqual(status, 0, output + error)
        self.assertIn("ok      checkout kit", output)

    def test_names_that_are_not_formulae_or_modules_are_refused_before_anything_runs(self):
        self.install_homebrew()
        for arguments in [["numpy; rm -rf ~"], ["--import", "os; import shutil"]]:
            status, _, error = self.qk(*arguments)
            self.assertEqual(status, 2, error)
            self.assertEqual(self.installs(), [])


# Two Macs on one file system, for qk doctor: FAKE_MAC names the Mac a command runs on. An Xcode is
# a directory whose version.MAC and runtimes.MAC.json say what that Mac has at its path, and
# FAKE_XCODES/default.MAC is that Mac's `xcode-select -p`.
FAKE_XCODE_SELECT = """#!/bin/sh
[ "$1" = -p ] && exec cat "$FAKE_XCODES/default.$FAKE_MAC"
exit 1
"""
FAKE_XCRUN = """#!/bin/sh
developer=${DEVELOPER_DIR:-$(xcode-select -p)}
case "$1" in
    xcodebuild) exec cat "$developer/version.$FAKE_MAC" ;;
    simctl) exec cat "$developer/runtimes.$FAKE_MAC.json" ;;
esac
exit 1
"""
# Another Mac is another Mac.
DOCTOR_SSH = FAKE_SSH.replace('HOME="$FAKE_HOME"', 'FAKE_MAC=there HOME="$FAKE_HOME"')
RELEASE = "Xcode 27.1\nBuild version 27A9275"
BETA = "Xcode 27.2\nBuild version 27B5028f"
RUNTIMES = [("iOS 27.1", "24B5070a"), ("macOS 27.1", "26B5091g")]
# offload_host.py itself, which FarmMacDoctorTests replaces as the text that ssh sends the fake other Mac.
OFFLOAD_HOST = Path(offload_host.__file__)


def stretched_host(path, clock="", limit=None):
    """Write offload_host.py to path, and return path's name, with its clocks, time.monotonic and subprocess's own,
    made waiting.stretched_clock's: then every limit that only catches a hang in what the fake other Mac runs of it
    for `qk doctor`, its commands' 60 s, ps and lsof among them, and the toolkit update's deadline and fetch,
    lengthens while the load during it lasts. The real file's limits are another Mac's own, for work on a Mac the
    gate does not load; the fake does that work here, and it gets the text, so nothing patched in this process
    reaches it. Those limits stretched once, as the test began, kept the factor of a moment before the load rose
    (#306 to #309). The clock is set on the file's first line, ahead of its docstring, so that its functions' default
    clocks are that one too and a traceback from it still names the file's own lines.

    clock, the text of stretched_clock's further arguments, such as a factor in place of stretch_reading's, and limit,
    which replaces the fake Mac's commands' 60 s, are for a test of that clock; a 60 s no longer found fails it."""
    source = OFFLOAD_HOST.read_text()
    if limit is not None:
        source, count = re.subn(r"timeout=60\b", f"timeout={limit}", source)
        if not count: raise AssertionError("offload_host.py no longer holds timeout=60")
    package = str(Path(waiting.__file__).parents[1])
    clock = f"_waiting.stretched_clock(time.monotonic{f', {clock}' if clock else ''})"
    path.write_text(f"import sys; sys.path.insert(0, {package!r}); from queuekeeper import waiting as _waiting; "
                    f"sys.path.remove({package!r}); import subprocess, time; time.monotonic = subprocess._time = {clock}; "
                    + source)
    return str(path)


class FarmMacDoctorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        home = base / "second-mac-home"
        home.mkdir()
        tools = base / "bin"
        tools.mkdir()
        for name, text in [("ssh", DOCTOR_SSH), ("login-shell", FAKE_SHELL), ("xcode-select", FAKE_XCODE_SELECT),
                           ("xcrun", FAKE_XCRUN)]:
            (tools / name).write_text(text)
            host_isolation.executable(tools / name)
        (tools / "python3").symlink_to(sys.executable)
        self.xcodes = base / "xcodes"
        self.xcodes.mkdir()
        self.project = base / "example"
        self.project.mkdir()
        (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example",
                                                                   "integration": "direct-main",
                                                                   "plugins": ["queuekeeper_apple"]}))
        self.home = home
        (base / "second-mac-tmp").mkdir()
        # Each Mac's device record; another Mac's defers physical devices to this Mac, as a run makes it.
        records = durable_scratch()
        self.addCleanup(records.cleanup)
        self.record_here = devices.Record(Path(records.name) / "here" / "device-handoff.json")
        self.record_there = devices.Record(Path(records.name) / "there" / "device-handoff.json")
        self.record_there.defer(offload_host.mac_name())
        self.environment = patch.dict(os.environ, {
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "FAKE_HOME": str(home),
            "FAKE_SHELL": str(tools / "login-shell"), "FAKE_XCODES": str(self.xcodes), "FAKE_MAC": "here",
            "FAKE_SLOTS": str(base / "second-mac-slots"),
            "FAKE_GATE": str(base / "second-mac-gate"), "FAKE_TMPDIR": str(base / "second-mac-tmp"),
            devices.OVERRIDE: str(self.record_here.path), "FAKE_DEVICE_RECORD": str(self.record_there.path)})
        self.environment.start()
        farm_fixture.use(self, "fake")
        os.environ.pop("DEVELOPER_DIR", None)
        # The Macs select the same Xcode 27.1, with the same runtimes.
        self.release = self.xcode("Xcode.app", here=(RELEASE, RUNTIMES), there=(RELEASE, RUNTIMES))
        self.select(here=self.release, there=self.release)
        # The fake other Mac is no address; ConnectionTests measure real ones.
        self.reached = {"hostname": "fake.local", "port": 22, "addressFamily": "any",
                        "addresses": [{"address": "192.0.2.7", "seconds": 0.004, "outcome": "connected"}]}
        self.connection = patch.object(remote, "connection", side_effect=lambda host: self.reached)
        self.connection.start()
        # Another Mac's work runs on this Mac here, in the gate beside other lanes, where fixed limits ran out on
        # 2026-11-07 (#251, #265), so they stretch with load as the tests' other bounds do. Every limit doctor sets in
        # this process is a subprocess.run's timeout, among them a literal 60 and ask's default, which no patch of
        # SURVEY_TIMEOUT reaches; REACH_TIMEOUT is none, since connection is faked and the fake ssh skips ConnectTimeout.
        # They are measured on subprocess's clock, which runs slower by the load read as they wait: stretched once as
        # they began, at a load of 15 to 25 on 18 cores, they ran out when it read 547 a minute later (#306 to #309).
        for stretching in [patch.object(subprocess, "_time", waiting.stretched_clock()),
                           patch.object(offload_host, "__file__", stretched_host(base / "offload_host.py"))]:
            stretching.start()
            self.addCleanup(stretching.stop)

    def tearDown(self):
        self.connection.stop()
        self.environment.stop()
        self.temp.cleanup()

    def xcode(self, name, **macs):
        """An Xcode at name, with the version and runtimes each Mac named has at that path."""
        developer = Path(self.temp.name).resolve() / name / "Contents/Developer"
        developer.mkdir(parents=True, exist_ok=True)
        for mac, (version, runtimes) in macs.items():
            (developer / f"version.{mac}").write_text(version + "\n")
            (developer / f"runtimes.{mac}.json").write_text(json.dumps({"runtimes": [
                {"name": runtime, "buildversion": build, "isAvailable": True} for runtime, build in runtimes]}))
        return developer

    def select(self, **macs):
        for mac, developer in macs.items():
            (self.xcodes / f"default.{mac}").write_text(f"{developer}\n")

    def doctor(self):
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()):
            status = cli.main(["--project", str(self.project), "doctor"])
        report = json.loads(output.getvalue())
        self.assertEqual(report["project"], "Example")
        # Its section was buildHost until historical issue 58, and no script reads the report.
        self.assertNotIn("buildHost", report)
        # One comparison for each of the farm's Macs: these tests have one, or none.
        self.assertEqual(len(report["farm"]), 1)
        return status, report["farm"][0]

    def test_doctors_update_of_the_farm_macs_toolkit_checkout_reaches_it_and_fetches(self):
        _origin, seed, checkout = toolkit_clone(Path(self.temp.name) / "kit-origin", self.home)
        start, tip = git(checkout, "rev-parse", "HEAD"), land(seed)
        found, missing = remote.update_there("fake")
        self.assertEqual((found["state"], found["head"], found["to"], found["fetched"]), ("updated", start, tip, True),
                         found)
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), tip)
        self.assertIsNone(missing)
        # On the same connection, which folder a plugin loads from it has no checkout of (#117).
        (self.home / "Development/kit").mkdir(parents=True)
        found, missing = remote.update_there("fake", ["kit", "absent"])
        self.assertEqual((found["state"], missing), ("current", ["absent"]), found)
        self.assertEqual(found["bareSiblings"], ["kit"])  # a folder with no .git is no checkout (#461)
        self.assertFalse((self.home / "Development/absent").exists())
        # Another Mac that cannot be reached is unchecked, and nothing is searched for or changed.
        with patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}), patch.object(remote, "rediscover", return_value=None):
            found, missing = remote.update_there("fake", ["absent"])
        self.assertEqual((found["state"], missing), ("unchecked", None), found)
        self.assertIn("Could not resolve hostname", found["reason"])

    def test_matching_macs_pass(self):
        status, found = self.doctor()
        self.assertEqual((status, found["errors"], found["unchecked"], found["leftovers"]), (0, [], [], []), found)
        self.assertEqual(found["host"], "fake")
        for side in ["local", "remote"]:
            self.assertEqual(found[side]["defaultDeveloperDir"], str(self.release))
            self.assertEqual(found[side]["xcode"], RELEASE)
            self.assertEqual(found[side]["runtimes"], ["iOS 27.1 (24B5070a)", "macOS 27.1 (26B5091g)"])

    def test_a_differing_default_or_selected_xcode_or_runtime_is_an_error(self):
        with self.subTest("default"):
            # As on 2026-10-26: the build host has this Mac's Xcode, but selects a beta by default.
            beta = self.xcode("Xcode-beta.app", there=(BETA, RUNTIMES))
            self.select(there=beta)
            status, found = self.doctor()
            self.assertEqual(status, 1)
            self.assertEqual(len(found["errors"]), 1, found)
            self.assertIn(f"`xcode-select -p` is {self.release} (Xcode 27.1, Build version 27A9275) on this Mac and "
                          f"{beta} (Xcode 27.2, Build version 27B5028f) on fake", found["errors"][0])
            self.assertIn("sudo xcode-select -s", found["errors"][0])
            self.select(there=self.release)
        with self.subTest("selected"):
            # The Xcode a run there uses differs: one error says so, not a second for the default.
            self.xcode("Xcode.app", there=(BETA, RUNTIMES))
            status, found = self.doctor()
            self.assertEqual(status, 1)
            self.assertEqual(len(found["errors"]), 1, found)
            self.assertIn(f"the Xcode at this Mac's developer directory, {self.release}, is Xcode 27.1, Build version "
                          "27A9275 on this Mac and Xcode 27.2, Build version 27B5028f on fake", found["errors"][0])
            self.assertIn("qk remote refuses", found["errors"][0])
            self.xcode("Xcode.app", there=(RELEASE, RUNTIMES))
        with self.subTest("runtimes"):
            self.xcode("Xcode.app", here=(RELEASE, [*RUNTIMES, ("iOS 27.2", "24C5028f")]))
            status, found = self.doctor()
            self.assertEqual(status, 1)
            self.assertEqual(len(found["errors"]), 1, found)
            self.assertIn("only this Mac has iOS 27.2 (24C5028f)", found["errors"][0])
            # Doctor evens them out itself (cli.fix_hosts, which host_isolation leaves out); the error remains
            # only when that fails.
            self.assertIn("`qk doctor` evens them out itself, deleting a runtime that no simulator but Xcode's "
                          "defaults uses and copying any other to the Mac that lacks it", found["errors"][0])
            self.assertNotIn("runtimesDiffer", found)

    def test_a_legacy_remote_inventory_can_report_xcode_without_runtimes(self):
        legacy = {"xcode": RELEASE, "defaultDeveloperDir": str(self.release), "defaultXcode": RELEASE,
                  "deviceRecord": {"deferredTo": offload_host.mac_name(), "physical": []},
                  "hostHealth": {}}
        # The Apple host program, which another Mac is sent whole, lists the default Xcode but no runtimes there.
        inventory = {"defaultDeveloperDir": str(self.release), "defaultXcode": RELEASE, "runtimes": None}
        legacy = {key: value for key, value in legacy.items() if key not in inventory}
        with patch.object(remote, "survey", return_value=legacy), \
                patch.object(remote, "ask", return_value=inventory):
            status, found = self.doctor()
        self.assertEqual((status, found["errors"]), (0, []), found)
        self.assertIn("the simulator runtimes, which simctl did not list on fake", found["unchecked"])

    def test_device_records_that_do_not_keep_physical_devices_here_alone_are_errors(self):
        devices.platforms.discover()
        name = offload_host.mac_name()
        self.assertEqual(self.doctor()[1]["remote"]["deviceRecord"]["deferredTo"], name)
        release_by = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
        with self.subTest("not yet deferred"):
            self.record_there.defer(None)
            status, found = self.doctor()
            self.assertEqual((status, found["errors"]), (0, []), found)
            self.assertEqual(found["unchecked"], ["whether fake's device record refuses physical devices: it defers "
                                                  "them to no Mac until the next qk remote run there"])
        with self.subTest("held there"):
            self.record_there.reserve("iPhone", owner="there", revision=0, purpose="p", release_by=release_by,
                                      device=PHONE)
            self.record_there.reserve("AndroidPhone", owner="there", revision=0, purpose="p", release_by=release_by,
                                      device=ANDROID_PHONE)
            self.record_there.reserve("Pool 1", owner="there", revision=0, purpose="p", release_by=release_by,
                                      device="avd:Pool_1")
            # The farm still recognizes an Apple entry written before the record marked physical devices.
            record = self.record_there.load()
            del record["devices"]["iPhone"][offload_host.PHYSICAL_DEVICE]
            self.record_there.path.write_text(json.dumps(record))
            status, found = self.doctor()
            self.assertEqual(status, 1)
            self.assertEqual(found["remote"]["deviceRecord"]["physical"], ["AndroidPhone", "iPhone"])
            self.assertIn("fake's device record holds the physical device of AndroidPhone, iPhone", found["errors"][0])
            self.record_there.release("iPhone", owner="there", revision=1, outcome="o", restoration="r")
            self.record_there.release("AndroidPhone", owner="there", revision=1, outcome="o", restoration="r")
        with self.subTest("physical device stays marked without its plugin"), \
                patch.object(devices.platforms, "PLATFORMS", []):
            entry = self.record_there.reserve("AndroidPhone", owner="there", revision=2, purpose="p",
                                              release_by=release_by)
            self.assertIs(entry[offload_host.PHYSICAL_DEVICE], True)
            with self.assertRaisesRegex(devices.Refused, "AndroidPhone holds a physical device"):
                self.record_there.defer(name)
            self.record_there.release("AndroidPhone", owner="there", revision=3, outcome="o", restoration="r")
            self.record_there.defer(name)
            with self.assertRaisesRegex(devices.Refused, "reserved in .+'s device record"):
                self.record_there.reserve("AndroidPhone", owner="there", revision=4, purpose="p",
                                          release_by=release_by)
            self.record_there.defer(None)
        with self.subTest("deferred elsewhere"):
            self.record_there.defer("another-mac")
            status, found = self.doctor()
            self.assertEqual(status, 1)
            self.assertEqual(len(found["errors"]), 1, found)
            self.assertIn(f"defers physical devices to another-mac, not this Mac ({name})", found["errors"][0])
            self.assertIn(f"`devices defer {name} --replace` there", found["errors"][0])
            self.record_there.defer(name, replace=True)
        with self.subTest("this Mac deferring"):
            self.record_here.defer("another-mac")
            status, found = self.doctor()
            self.assertEqual(status, 1)
            self.assertEqual(len(found["errors"]), 1, found)
            self.assertIn("this Mac's device record defers physical devices to another-mac", found["errors"][0])
            self.record_here.defer(None)
        self.assertEqual(self.doctor()[0], 0)

    def test_a_process_left_in_a_checkout_is_listed_and_is_no_error(self):
        checkout = self.home / remote.ROOT / "checkouts/Example/0/Example"
        checkout.mkdir(parents=True)
        left = subprocess.Popen(["sleep", "60"], cwd=checkout)
        # The owner's own process elsewhere is not the toolkit's.
        other = subprocess.Popen(["sleep", "61"], cwd=self.home)
        try:
            status, found = self.doctor()
            start = " ".join(resources.process_start(left.pid).split())
        finally:
            for process in [left, other]:
                process.kill()
                process.wait()
        self.assertEqual((status, found["errors"], found["unchecked"]), (0, [], []), found)
        self.assertEqual([(row["pid"], row["start"], row["command"], row["place"], row["path"])
                          for row in found["leftovers"]], [(left.pid, start, "sleep 60", "checkout", str(checkout.resolve()))])

    def test_an_unreachable_or_unconfigured_farm_mac_is_named_with_what_was_not_checked(self):
        # As when this Mac is away from another Mac's network: work then runs here, so it is no error.
        with patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"}):
            status, found = self.doctor()
        self.assertEqual((status, found["errors"]), (0, []), found)
        self.assertEqual(len(found["unchecked"]), 1, found)
        self.assertIn("fake, which cannot be reached, so work runs on this Mac until it can: fake cannot be reached: "
                      "ssh: Could not resolve hostname fake", found["unchecked"][0])
        # This Mac's side is still reported.
        self.assertEqual(found["local"]["xcode"], RELEASE)
        # Another Mac that answers but refuses the login is misconfigured, and an error.
        with patch.dict(os.environ, {"FAKE_DENIED": "1"}):
            status, found = self.doctor()
        self.assertEqual(status, 1)
        self.assertEqual(len(found["errors"]), 1, found)
        self.assertIn("ssh reached fake but could not log in: someone@fake: Permission denied", found["errors"][0])
        self.assertIn("fake's default Xcode, its Xcode at this Mac's developer directory and its simulator runtimes",
                      found["unchecked"][0])
        with farm_fixture.only():
            status, found = self.doctor()
        self.assertEqual((status, found["host"], found["errors"]), (0, None, []), found)
        self.assertIn("the farm has no Mac that takes work now", found["unchecked"][0])

    def test_first_addresses_that_keep_each_connection_waiting_are_an_error(self):
        # As until 2026-10-27: the .local name resolved first to a link-local IPv6 address that never
        # answered, so each connection waited 10 s before trying IPv4.
        dead = {"address": "fe80::1%en0", "seconds": 10.001, "outcome": "no answer in 10 s"}
        used = {"address": "192.0.2.7", "seconds": 0.004, "outcome": "connected"}
        later = {"address": "2001:db8::7", "outcome": "not tried: ssh connects to the one before it"}
        self.reached["addresses"] = [dead, used, later]
        status, found = self.doctor()
        self.assertEqual(status, 1)
        self.assertEqual(found["connection"], self.reached)
        self.assertEqual(len(found["errors"]), 1, found)
        for text in ["ssh tries 1 address of fake.local that does not answer before 192.0.2.7, which answered in 0.00 s: "
                     "fe80::1%en0, no answer in 10 s (10.0 s)", "up to ConnectTimeout's 10 s for it",
                     "add `AddressFamily inet` under `Host fake` in ~/.ssh/config, so ssh tries only IPv4"]:
            self.assertIn(text, found["errors"][0])
        # The rest of the comparison still runs, and passes.
        self.assertEqual((found["unchecked"], found["leftovers"]), ([], []), found)
        with self.subTest("the same family"):
            self.reached["addresses"] = [{**dead, "address": "192.0.2.9"}, used]
            status, found = self.doctor()
            self.assertEqual(status, 1)
            self.assertIn("ssh tries 1 address of fake.local that does not answer before 192.0.2.7", found["errors"][0])
            self.assertIn("make those addresses answer, or name in `Host fake`", found["errors"][0])
            self.assertNotIn("AddressFamily", found["errors"][0])
        with self.subTest("refused at once"):
            # ssh moves on from a refusal at once, so it costs nothing.
            self.reached["addresses"] = [{**dead, "seconds": 0.001, "outcome": "Connection refused"}, used]
            self.assertEqual(self.doctor()[0], 0)
        with self.subTest("the first answers"):
            self.reached["addresses"] = [used, later]
            self.assertEqual(self.doctor()[0], 0)
        with self.subTest("none answers"):
            # The comparison that connects says what is wrong; this adds nothing.
            self.reached["addresses"] = [dead, {**dead, "address": "192.0.2.7"}]
            status, found = self.doctor()
            self.assertEqual((status, found["errors"]), (0, []), found)
        with self.subTest("through a proxy"):
            self.reached = {"hostname": "fake", "port": 22, "addressFamily": "any",
                            "unchecked": "how ssh connects to fake, which it reaches through jump"}
            status, found = self.doctor()
            self.assertEqual((status, found["errors"], found["unchecked"]),
                             (0, [], ["how ssh connects to fake, which it reaches through jump"]), found)

    def test_the_limits_doctor_runs_under_here_stretch_with_load_and_still_end(self):
        # A ps that outlasted the fake other Mac's limit gave the failures of #265: no census, so no leftovers.
        temp = Path(self.temp.name)
        ps = temp / "bin/ps"
        ps.write_text('#!/bin/sh\nsleep 1\nexec /bin/ps "$@"\n')
        host_isolation.executable(ps)
        self.assertEqual(Path(offload_host.__file__).parent, temp)
        # #306 to #309: each limit was set at a factor of 1 and the load rose while it ran. A stretch read once at
        # the start, 1, and at every later look, 1000, as such a load gives, lets a limit shorter than the work last.
        rising = lambda: itertools.chain([1], itertools.repeat(1000)).__next__
        with patch.object(subprocess, "_time", waiting.stretched_clock(factor=rising(), every=0)):
            self.assertEqual(subprocess.run(["sleep", "1"], timeout=0.2).returncode, 0)
        # The stretch is finite and only load makes it: a limit on an idle host stays as it is, and it still ends.
        with patch.object(subprocess, "_time", waiting.stretched_clock(factor=lambda: 1, every=0)), \
                self.assertRaises(subprocess.TimeoutExpired):
            subprocess.run(["sleep", "1"], timeout=0.2)
        # What the fake runs is the file on that clock, line for line: a limit shorter than ps loses the census at a
        # factor of 1, and the same limit keeps it when the load rises as ps runs.
        sent = Path(stretched_host(temp / "sent.py")).read_text().splitlines()
        original = OFFLOAD_HOST.read_text().splitlines()
        self.assertEqual((sent[0].endswith(original[0]), sent[1:]), (True, original[1:]))
        self.assertIn("time.monotonic = subprocess._time = _waiting.stretched_clock(time.monotonic); ", sent[0])
        with patch.object(offload_host, "__file__", stretched_host(temp / "idle.py", "lambda: 1, every=0", limit=0.2)):
            self.assertEqual(remote.leftover_census("fake"), (None, "ps listed no processes"))
        risen = "__import__('itertools').chain([1], __import__('itertools').repeat(1000)).__next__, every=0"
        with patch.object(offload_host, "__file__", stretched_host(temp / "risen.py", risen, limit=0.2)):
            census, missing = remote.leftover_census("fake")
        self.assertIsNone(missing)
        self.assertIsInstance(census["leftovers"], list)


# `ssh -G` for ConnectionTests: the settings FAKE_SETTINGS names, one per line.
SETTINGS_SSH = """#!/bin/sh
[ "$1" = -G ] || exit 255
printf '%b' "$FAKE_SETTINGS"
"""


class ConnectionTests(unittest.TestCase):
    """remote.connection over real sockets on this Mac: a port that listens and one that refuses, with
    getaddrinfo answering for another Mac's name."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        tools = Path(self.temp.name) / "bin"
        tools.mkdir()
        (tools / "ssh").write_text(SETTINGS_SSH)
        host_isolation.executable(tools / "ssh")
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        closed = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        closed.bind(("127.0.0.1", 0))
        self.closed = closed.getsockname()[1]
        closed.close()
        self.environment = patch.dict(os.environ, {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
                                                   "FAKE_SETTINGS": f"hostname fake.local\\nport {self.port}\\n"})
        self.environment.start()
        self.asked = []

    def tearDown(self):
        self.environment.stop()
        self.listener.close()
        self.temp.cleanup()

    def resolving(self, *ports):
        """getaddrinfo for fake.local: 127.0.0.1 at each of ports, in order."""
        def resolve(name, port, family=0, kind=0, *rest):
            self.asked.append((name, port, family, kind))
            if name != "fake.local": raise socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", each)) for each in ports]
        return patch.object(remote.socket, "getaddrinfo", side_effect=resolve)

    def test_addresses_are_connected_to_in_order_until_one_answers_as_ssh_does(self):
        with self.resolving(self.closed, self.port, self.port):
            found = remote.connection("worker")
        self.assertEqual(self.asked, [("fake.local", self.port, socket.AF_UNSPEC, socket.SOCK_STREAM)])
        self.assertEqual((found["hostname"], found["port"], found["addressFamily"]), ("fake.local", self.port, "any"))
        outcomes = [(entry["address"], entry["outcome"]) for entry in found["addresses"]]
        self.assertEqual(outcomes, [("127.0.0.1", "Connection refused"), ("127.0.0.1", "connected"),
                                    ("127.0.0.1", "not tried: ssh connects to the one before it")])
        self.assertNotIn("seconds", found["addresses"][2])
        # A refusal costs ssh nothing, so it is no error.
        self.assertIsNone(remote.slow_connection("worker", found))

    def test_an_address_that_does_not_answer_keeps_ssh_waiting_for_its_connect_timeout(self):
        real = remote.reach
        def reach(address, family, timeout):
            # The first address takes no connection and sends no refusal, as a link-local address
            # that nothing on the network carries does.
            if address[1] == self.closed: return timeout, f"no answer in {timeout} s"
            return real(address, family, timeout)
        with self.resolving(self.closed, self.port), patch.object(remote, "reach", side_effect=reach):
            found = remote.connection("worker")
        self.assertEqual([entry["outcome"] for entry in found["addresses"]], ["no answer in 10 s", "connected"])
        self.assertIn("ssh tries 1 address of fake.local that does not answer before 127.0.0.1",
                      remote.slow_connection("worker", found))

    def test_reach_times_a_connection_and_names_a_refusal_or_silence(self):
        seconds, failure = remote.reach(("127.0.0.1", self.port), socket.AF_INET, stretched(5))
        self.assertIsNone(failure)
        self.assertLess(seconds, stretched(5))
        self.assertEqual(remote.reach(("127.0.0.1", self.closed), socket.AF_INET, 5)[1], "Connection refused")
        with patch.object(socket.socket, "connect", side_effect=socket.timeout("timed out")):
            self.assertEqual(remote.reach(("127.0.0.1", self.port), socket.AF_INET, 3)[1], "no answer in 3 s")

    def test_ssh_settings_choose_the_family_and_a_proxy_or_unresolved_name_is_reported(self):
        with self.subTest("AddressFamily inet"):
            with patch.dict(os.environ, {"FAKE_SETTINGS": f"hostname fake.local\\nport {self.port}\\naddressfamily inet\\n"}), \
                    self.resolving(self.port):
                found = remote.connection("worker")
            self.assertEqual(self.asked[-1][2], socket.AF_INET)
            self.assertEqual(found["addresses"][0]["outcome"], "connected")
        with self.subTest("a proxy"):
            with patch.dict(os.environ, {"FAKE_SETTINGS": "hostname fake.local\\nproxyjump gateway\\n"}), \
                    self.resolving(self.port):
                asked = len(self.asked)
                found = remote.connection("worker")
            self.assertEqual(found["unchecked"], "how ssh connects to worker, which it reaches through gateway")
            self.assertNotIn("addresses", found)
            self.assertEqual(len(self.asked), asked)
        with self.subTest("unresolved"):
            with patch.dict(os.environ, {"FAKE_SETTINGS": "hostname gone.local\\n"}), self.resolving(self.port):
                found = remote.connection("worker")
            self.assertEqual((found["hostname"], found["port"]), ("gone.local", 22))
            self.assertIn("nodename nor servname provided", found["unresolved"])
            self.assertIsNone(remote.slow_connection("worker", found))
        with self.subTest("no settings"):
            # ssh that says nothing leaves the host's own name.
            with patch.dict(os.environ, {"FAKE_SETTINGS": ""}), self.resolving(self.port):
                found = remote.connection("fake.local")
            self.assertEqual((found["hostname"], found["port"], found["addressFamily"]), ("fake.local", 22, "any"))

    def test_an_unresolved_local_name_is_named_as_multicast_dns(self):
        local = remote.unreachable("worker", "ssh: Could not resolve hostname mac.local: nodename nor servname "
                                                 "provided, or not known")
        self.assertIn("worker cannot be reached: ssh: Could not resolve hostname mac.local", local.problem)
        self.assertIn("mac.local is a multicast DNS name, which resolves only while the Macs are awake on one network",
                      local.fix)
        self.assertIn("`dscacheutil -q host -a name mac.local`", local.fix)
        self.assertIn("until `ssh worker true` succeeds without a prompt", local.fix)
        for detail in ["ssh: Could not resolve hostname mac.example.com: nodename nor servname provided, or not known",
                       "ssh: connect to host mac.local port 22: Operation timed out", None]:
            with self.subTest(detail):
                other = remote.unreachable("worker", detail)
                self.assertNotIn("multicast", other.fix)
                self.assertIn("wake worker and connect it to the network", other.fix)

    def test_a_timeout_says_whether_the_address_answered_and_whether_this_mac_slept_meanwhile(self):
        # ssh's lines for each phase, as OpenSSH 10.3p1 said them against a listener on 127.0.0.1.
        silent = "Connection to 192.0.2.7 port 22 timed out"
        made = "ssh's TCP connection was made, so the address answered, and then"
        cases = [
            ("no answer", "ssh: connect to host 192.0.2.7 port 22: Operation timed out", 1000.0, 1000.0,
             ["nothing answered ssh's TCP connection in ConnectTimeout's 10 s"], ["wake worker and connect it"],
             made),
            ("no banner", f"{remote.NO_BANNER}\n{silent}", 1000.0, 1000.0,
             [f"{silent}; {made} no SSH banner came in ConnectTimeout's 10 s"],
             ["see whether worker is overloaded or its sshd is stuck"], "wake worker"),
            ("silent", silent, 1000.0, 1000.0 + remote.SLEEP_NOTED - 0.5, [f"{made} the SSH exchange timed out"],
             ["see whether worker is overloaded", "until `ssh worker true` succeeds"], "slept"),
            ("slept", silent, 1000.0, 1210.0,
             [f"{made} the SSH exchange timed out; this Mac slept for 210 s while ssh waited, and a Mac asleep "
              "answers nothing, so the timeout says nothing of worker"],
             ["keep this Mac awake while queuekeeper connects to worker", "`ssh worker true` shows whether"],
             "wake worker"),
            ("slept resolving", "ssh: Could not resolve hostname mac.local: nodename nor servname provided, or not "
             "known", 1000.0, 1300.0, ["this Mac slept for 300 s while ssh waited"], ["keep this Mac awake"],
             "multicast"),
            ("unread", silent, None, 1210.0, [f"{made} the SSH exchange timed out"], ["see whether"], "slept"),
            ("unreadable", silent, 1000.0, None, [f"{made} the SSH exchange timed out"], ["see whether"], "slept"),
        ]
        for name, detail, before, after, problem, fix, absent in cases:
            with self.subTest(name), patch.object(remote, "asleep", return_value=after) as clock:
                found = remote.unreachable("worker", detail, before)
            self.assertTrue(found.problem.startswith("worker cannot be reached: "), found.problem)
            for text in problem: self.assertIn(text, found.problem)
            for text in fix: self.assertIn(text, found.fix)
            self.assertNotIn(absent, found.problem + found.fix)
            # Without a reading from when ssh started, there is nothing to compare.
            if before is None: clock.assert_not_called()


# Starts as a fake ps listing prints them: the day of the month is padded, which a guard's record
# and a slot lock's are not.
EARLY, LATER, PADDED = "Mon Oct 26 03:12:45 2026", "Tue Oct 27 10:40:01 2026", "Wed Oct  7 09:05:03 2026"
# When a run admitted at LATER booted its simulator, and when its test run's xcodebuild started DTServiceHub.
BOOTED, TESTING = "Tue Oct 27 10:40:03 2026", "Tue Oct 27 10:43:12 2026"
DTSERVICEHUB = "/Applications/Xcode.app/Contents/SharedFrameworks/DVTInstrumentsFoundation.framework/Resources/DTServiceHub"
DEVICE = "0A1B2C3D-4E5F-4A6B-8C7D-9E0F1A2B3C4D"


class LeftoverCensusTests(unittest.TestCase):
    """offload_host.leftovers over fake ps and lsof listings of another Mac whose home is a temporary
    directory, with its own admission guard and log."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name).resolve()
        self.home = base / "home"
        self.checkout = self.home / remote.ROOT / "checkouts/Example/0/Example"
        self.checkout.mkdir(parents=True)
        self.slots = base / "slots"
        self.slots.mkdir()
        # As another Mac's TMPDIR names it; lsof names the same directory under /private.
        self.temporary = "/var/folders/zz/fake/T/"
        self.record = base / "device-handoff.json"
        self.environment = patch.dict(os.environ, {"HOME": str(self.home), "TMPDIR": self.temporary,
                                                   "HEAVY_SLOT_DIR": str(self.slots), "QUEUEKEEPER_GATE_LOCK_FILE": str(base / "gate"),
                                                   "QUEUEKEEPER_DEVICE_RECORD": str(self.record)})
        self.environment.start()
        self.guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        self.log = self.slots / "admissions.jsonl"
        self.uid = os.getuid()
        self.table, self.directories, self.writes = {}, {}, {}

    def tearDown(self):
        self.environment.stop()
        self.temp.cleanup()

    def process(self, pid, parent, args, cwd=None, start=EARLY, uid=None, written=0):
        self.table[pid] = (parent, self.uid if uid is None else uid, start, args)
        if cwd is None: self.directories.pop(pid, None)
        else: self.directories[pid] = cwd
        self.writes[pid] = written

    def listed(self, command):
        if command[0] == "ps":
            return "".join(f"{pid:>6} {parent:>6} {uid:>5} {start} {args}\n"
                           for pid, (parent, uid, start, args) in self.table.items())
        if command[0] == "lsof":
            # lsof lists the census's own process too.
            return "".join(f"p{pid}\nfcwd\nn{cwd}\n" for pid, cwd in [(os.getpid(), self.home), *self.directories.items()])
        return None

    def census(self):
        found = offload_host.leftovers(remote.ROOT, listed=self.listed, written=self.writes.get)
        self.assertEqual(found["unchecked"], [])
        return {row["pid"]: row for row in found["leftovers"]}

    def owner(self, pid, start):
        self.guard.write_text(json.dumps({"vocaroEngineering": 1, "owners": {"a" * 32: {
            "pid": pid, "start": start, "label": "swift build", "exclusive": False, "model": False}}}))

    def admission(self, pid, start, *events):
        """The admission log's lines for pid's admission, each event that many seconds after start."""
        lines = [{"time": datetime.fromtimestamp(offload_host.started(start) + after, timezone.utc).isoformat(timespec="seconds"),
                  "event": event, "identity": "c" * 32, "pid": pid, "kind": "heavy", "label": "Example ios-tests",
                  **({"slots": [0], "waited": 0.01} if event == "admitted" else
                     {"outcome": "released", "slots": [0], "held": 400.0})} for event, after in events]
        self.log.write_text("".join(json.dumps(line) + "\n" for line in lines))

    def reserve(self, udid, **entry):
        """A device record whose pool member udid is reserved, as simulators/pool.py reserves it."""
        self.record.write_text(json.dumps({"vocaroDeviceHandoff": 1, "revision": 1, "devices": {"Example iPhone 17 Pro 1": {
            "revision": 1, "device": udid, "ownerChatID": "simulator-tests-1", "state": "reserved", "activeRun": False,
            "purpose": "qk simulator-tests Example", **entry}}}))

    def ios_tests(self):
        """An ios-tests lane's run in the checkout, admitted at LATER, as another Mac runs one: qk
        simulator-tests names its devices by their kind, and CoreSimulator starts the reserved member's
        launchd_sim under launchd, with the simulator's processes below it."""
        self.process(5000, 900, f"/usr/bin/python3 {self.checkout.parent}/example-project/bin/qk --project "
                     f"{self.checkout} run ios-tests", cwd=str(self.checkout), start=LATER)
        self.process(5010, 5000, "/usr/bin/python3 scripts/qk simulator-tests --scheme Example --runtime "
                     "com.apple.CoreSimulator.SimRuntime.iOS-27-0 --device iPhone-17-Pro", cwd=str(self.checkout), start=LATER)
        devices = self.home / offload_host.DEVICES
        self.process(7000, 1, f"launchd_sim {devices}/{DEVICE}/data/var/run/launchd_bootstrap.plist", start=BOOTED)
        self.process(7001, 7000, "/Library/Developer/CoreSimulator/Volumes/iOS_24B5070a/Library/Developer/"
                     "CoreSimulator/Profiles/Runtimes/iOS 27.0.simruntime/Contents/Resources/RuntimeRoot/System/Library/"
                     "CoreServices/SpringBoard.app/SpringBoard", start=BOOTED)
        self.process(7002, 7000, f"{devices}/{DEVICE}/data/Containers/Bundle/Application/X/Example.app/Example",
                     start=BOOTED, written=1 << 20)
        # The test runner in the simulator names the bundle the run built in its checkout.
        self.process(7003, 7000, f"xctest {self.checkout}/.build/ios-validation/Build/Products/Debug-iphonesimulator/"
                     "ExampleTests.xctest", start=BOOTED)
        self.admission(5000, LATER, ("admitted", 1))

    def test_an_orphan_is_listed_with_its_start_command_and_writes_unless_a_live_run_holds_it(self):
        self.process(4242, 1, "python3 -m unittest discover -s tests", cwd=str(self.checkout), written=1_700_000_000_000)
        self.process(4250, 4242, "/usr/bin/python3 writer.py", cwd="/private/tmp", written=3 << 30)
        # Named by its command line alone, as a compiler names its sources.
        self.process(4300, 1, f"/usr/bin/swift-frontend -frontend -c {self.checkout}/Sources/A.swift -o A.o")
        rows = self.census()
        self.assertEqual(list(rows), [4242, 4300])
        row = rows[4242]
        self.assertEqual((row["parent"], row["start"], row["command"], row["place"], row["path"], row["written"]),
                         (1, EARLY, "python3 -m unittest discover -s tests", "checkout", str(self.checkout),
                          1_700_000_000_000))
        self.assertEqual(row["descendants"], [{"pid": 4250, "command": "/usr/bin/python3 writer.py", "written": 3 << 30}])
        self.assertEqual((rows[4300]["path"], rows[4300]["cwd"]), (f"{self.checkout}/Sources/A.swift", None))
        # Negative control: under a live run of offload_host.py, which its checkout's slot lock records.
        self.process(900, 1, "python3 -c SOURCE PLAN", cwd=str(self.home))
        self.process(4242, 900, "python3 -m unittest discover -s tests", cwd=str(self.checkout))
        self.process(4300, 4242, f"/usr/bin/swift-frontend -frontend -c {self.checkout}/Sources/A.swift -o A.o")
        record = self.checkout.parents[1] / "0.lock"
        record.write_text(json.dumps({"pid": 900, "start": EARLY}) + "\n")
        self.assertEqual(self.census(), {})
        # A record whose PID another process now has is no live run's.
        record.write_text(json.dumps({"pid": 900, "start": LATER}) + "\n")
        self.assertEqual(list(self.census()), [4242])

    def test_an_admitted_runs_processes_are_not_listed_until_its_admission_ends(self):
        self.process(5000, 1, f"/usr/bin/python3 {self.checkout.parent}/example-project/bin/qk admit -- swift build",
                     cwd=str(self.checkout), start=PADDED)
        self.process(5001, 5000, f"swift-build --package-path {self.checkout}", start=PADDED, written=5 << 30)
        with self.subTest("guard"):
            self.owner(5000, "Wed Oct 7 09:05:03 2026")
            self.assertEqual(self.census(), {})
            # Negative control: an owner whose PID another process took over accounts for nothing.
            self.owner(5000, "Wed Oct 7 09:05:04 2026")
            rows = self.census()
            self.assertEqual(list(rows), [5000])
            self.assertEqual([descendant["pid"] for descendant in rows[5000]["descendants"]], [5001])
            self.guard.unlink()
        with self.subTest("log"):
            began = offload_host.started("Wed Oct 7 09:05:03 2026")
            def line(event, after, **fields):
                moment = datetime.fromtimestamp(began + after, timezone.utc).isoformat(timespec="seconds")
                return json.dumps({"time": moment, "event": event, "identity": "b" * 32, "pid": 5000, "kind": "heavy",
                                   "label": "swift build", **fields}) + "\n"
            self.log.write_text(line("admitted", 2, slots=[0], waited=0.5))
            self.assertEqual(self.census(), {})
            # Negative control: its end, logged in the newer generation, leaves nothing accounting for it.
            self.log.rename(self.slots / "admissions.1.jsonl")
            self.log.write_text(line("ended", 90, outcome="uncertain", slots=[0], held=88.0))
            self.assertEqual(list(self.census()), [5000])
            # And an admission older than the process is another process's, whose PID it took over.
            (self.slots / "admissions.1.jsonl").unlink()
            self.log.write_text(line("admitted", -3600, slots=[0], waited=0.5))
            self.assertEqual(list(self.census()), [5000])

    def test_the_owners_other_processes_are_not_listed_unless_they_run_from_a_runs_places(self):
        self.process(6000, 1, "/Applications/Safari.app/Contents/MacOS/Safari", cwd=str(self.home))
        # macOS's own agent in the temporary directory, as IMTransferAgent works on the Macs.
        self.process(6001, 1, "/System/Library/PrivateFrameworks/IMTransferServices.framework/IMTransferAgent.app/"
                     "Contents/MacOS/IMTransferAgent", cwd="/private" + self.temporary + "com.apple.imtransferservices")
        # Another account's shell in a checkout.
        self.process(6002, 1, "-zsh", cwd=str(self.checkout), uid=self.uid + 1)
        self.assertEqual(self.census(), {})
        # Negative controls: the same program working in a checkout, and the owner's own in the temporary directory.
        self.process(6000, 1, "/Applications/Safari.app/Contents/MacOS/Safari", cwd=str(self.checkout))
        self.process(6003, 1, "/usr/bin/python3 helper.py", cwd="/private" + self.temporary + "tmpabc")
        rows = self.census()
        self.assertEqual(sorted(rows), [6000, 6003])
        self.assertEqual((rows[6003]["place"], rows[6003]["path"]),
                         ("temporary directory", "/private" + self.temporary + "tmpabc"))

    def test_a_simulator_no_live_run_names_is_listed_with_its_processes(self):
        devices = self.home / offload_host.DEVICES
        self.process(7000, 1, f"launchd_sim {devices}/{DEVICE}/data/var/run/launchd_bootstrap.plist", written=10 << 20)
        self.process(7001, 7000, "/Library/Developer/CoreSimulator/Volumes/iOS_24B5070a/Library/Developer/"
                     "CoreSimulator/Profiles/Runtimes/iOS 27.1.simruntime/Contents/Resources/RuntimeRoot/System/Library/"
                     "CoreServices/SpringBoard.app/SpringBoard", written=1 << 20)
        self.process(7002, 7000, f"{devices}/{DEVICE}/data/Containers/Bundle/Application/X/Example.app/Example",
                     written=200 << 30)
        rows = self.census()
        self.assertEqual(list(rows), [7000])
        self.assertEqual((rows[7000]["place"], rows[7000]["simulator"]), ("simulator", DEVICE))
        self.assertEqual([descendant["pid"] for descendant in rows[7000]["descendants"]], [7002, 7001])
        # Negative control: a live admitted run that names the device by its identifier accounts for it.
        self.process(5000, 1, "/usr/bin/python3 qk admit -- xcodebuild test", start=LATER)
        self.process(5001, 5000, f"xcodebuild test -destination id={DEVICE.lower()}", start=LATER)
        self.owner(5000, LATER)
        self.assertEqual(self.census(), {})

    def test_a_simulator_the_device_record_holds_for_a_live_run_is_not_listed_until_its_admission_ends(self):
        self.ios_tests()
        # The pool records the process that reserved the member, however its start is spaced.
        self.reserve(DEVICE, **{devices.HOLDER: {"pid": 5010, "start": "Tue Oct 27  10:40:01  2026"}})
        self.assertEqual(self.census(), {})
        with self.subTest("an active run's process"):
            self.reserve(DEVICE, activeRun=True, hostProcessIdentifier=5010, hostProcessStart=LATER)
            self.assertEqual(self.census(), {})
            # Negative control: an entry that records no active run names no process.
            self.reserve(DEVICE, activeRun=False, hostProcessIdentifier=5010, hostProcessStart=LATER)
            self.assertEqual(list(self.census()), [7000])
        self.reserve(DEVICE, **{devices.HOLDER: {"pid": 5010, "start": LATER}})
        # Negative controls. The device's launchd_sim is listed, with every process below it, once
        # the admission has ended and its processes are gone, though the record still holds the member.
        self.admission(5000, LATER, ("admitted", 1), ("ended", 455))
        del self.table[5000], self.table[5010]
        rows = self.census()
        self.assertEqual(list(rows), [7000])
        self.assertEqual((rows[7000]["parent"], rows[7000]["place"], rows[7000]["simulator"]), (1, "simulator", DEVICE))
        self.assertEqual(sorted(descendant["pid"] for descendant in rows[7000]["descendants"]), [7001, 7002, 7003])
        # So it is while the holder runs after its admission ended: no live run is left to hold the device.
        self.ios_tests()
        self.admission(5000, LATER, ("admitted", 1), ("ended", 455))
        rows = self.census()
        self.assertIn(7000, rows)
        self.assertNotIn(7003, rows)
        # And while the admission is live, for a holder whose PID another process took over, and for a released entry.
        self.admission(5000, LATER, ("admitted", 1))
        self.reserve(DEVICE, **{devices.HOLDER: {"pid": 5010, "start": EARLY}})
        self.assertEqual(list(self.census()), [7000])
        self.reserve(DEVICE, **{devices.HOLDER: {"pid": 5010, "start": LATER}, "state": "released"})
        self.assertEqual(list(self.census()), [7000])

    def test_an_xcode_service_that_started_in_a_checkout_during_a_live_admission_there_is_not_listed_until_it_ends(self):
        self.ios_tests()
        del self.table[7000], self.table[7001], self.table[7002], self.table[7003]
        # xcodebuild has ended, and launchd has adopted the DTServiceHub it started in the checkout.
        self.process(8000, 1, DTSERVICEHUB, cwd=str(self.checkout), start=TESTING, written=4 << 10)
        self.assertEqual(self.census(), {})
        with self.subTest("the guard's owner, without the log"):
            self.log.unlink()
            self.owner(5000, LATER)
            self.assertEqual(self.census(), {})
            self.guard.unlink()
            self.admission(5000, LATER, ("admitted", 1))
        # Negative controls, while the admission is live: one that started before the admission, from
        # an earlier run; one in another checkout; and a program of the run's that is not Xcode's.
        self.process(8001, 1, DTSERVICEHUB, cwd=str(self.checkout), start=EARLY)
        other = self.checkout.parents[1] / "1/Example"
        self.process(8002, 1, DTSERVICEHUB, cwd=str(other), start=TESTING)
        self.process(8003, 1, "/usr/bin/python3 writer.py", cwd=str(self.checkout), start=TESTING)
        self.assertEqual(sorted(self.census()), [8001, 8002, 8003])
        # Once the admission has ended, the run's own DTServiceHub is listed too.
        for pid in (8001, 8002, 8003): del self.table[pid]
        self.admission(5000, LATER, ("admitted", 1), ("ended", 455))
        del self.table[5000], self.table[5010]
        rows = self.census()
        self.assertEqual(list(rows), [8000])
        self.assertEqual((rows[8000]["place"], rows[8000]["cwd"], rows[8000]["written"]),
                         ("checkout", str(self.checkout), 4 << 10))

    def test_an_app_a_ui_test_launched_from_a_checkout_during_a_live_admission_there_is_not_listed_until_it_ends(self):
        # A ExampleProject Mac test run's app and its converter service, which launchd starts for the UI test, were
        # listed as left over while their run went on (2026-11-03, historical issue 129).
        self.ios_tests()
        del self.table[7000], self.table[7001], self.table[7002], self.table[7003]
        products = self.checkout / ".build/DerivedData/mac-tests/Build/Products/Debug/Example.app/Contents"
        app = f"{products}/MacOS/Example --reader-scene-qualification -ApplePersistenceIgnoreState YES"
        service = f"{products}/XPCServices/ExampleConverter.xpc/Contents/MacOS/ExampleConverter"
        self.process(8000, 1, app, cwd="/", start=TESTING, written=4 << 10)
        self.process(8001, 1, service, cwd="/", start=TESTING)
        self.assertEqual(self.census(), {})
        # Negative controls, while the admission is live: the app of an earlier run, one built in another
        # checkout, a bundle's resource that is no executable, and a program of the run's that is no bundle.
        self.process(8002, 1, app, cwd="/", start=EARLY)
        other = str(self.checkout.parents[1] / "1/Example")
        self.process(8003, 1, app.replace(str(self.checkout), other), cwd="/", start=TESTING)
        self.process(8004, 1, f"/bin/sh {products}/Resources/helper.sh", cwd="/", start=TESTING)
        self.process(8005, 1, "/usr/bin/python3 writer.py", cwd=str(self.checkout), start=TESTING)
        self.assertEqual(sorted(self.census()), [8002, 8003, 8004, 8005])
        # Once the admission has ended, the run's own app is listed too.
        for pid in (8002, 8003, 8004, 8005): del self.table[pid]
        self.admission(5000, LATER, ("admitted", 1), ("ended", 455))
        del self.table[5000], self.table[5010]
        self.assertEqual(sorted(self.census()), [8000, 8001])

    def test_a_census_that_cannot_read_says_so_and_one_that_fails_says_why(self):
        self.assertEqual(offload_host.leftovers(remote.ROOT, listed=lambda command: None), {"error": "ps listed no processes"})
        # Without lsof's working directories, only command lines place a process.
        self.process(4242, 1, "python3 -m unittest", cwd=str(self.checkout))
        found = offload_host.leftovers(remote.ROOT, listed=lambda command: self.listed(command) if command[0] == "ps" else None,
                                     written=self.writes.get)
        self.assertEqual(found["leftovers"], [])
        self.assertEqual(len(found["unchecked"]), 1, found)
        self.assertIn("working directories, which lsof did not list", found["unchecked"][0])
        # A device record that cannot be read holds no simulator for a run, and says so.
        del self.table[4242]
        self.ios_tests()
        self.reserve(DEVICE, **{devices.HOLDER: {"pid": 5010, "start": LATER}})
        self.assertEqual(self.census(), {})
        self.record.write_text("{")
        found = offload_host.leftovers(remote.ROOT, listed=self.listed, written=self.writes.get)
        self.assertEqual([row["pid"] for row in found["leftovers"]], [7000])
        self.assertEqual(len(found["unchecked"]), 1, found)
        self.assertIn(f"the device record {self.record}, which could not be read", found["unchecked"][0])
        with patch.object(offload_host, "leftovers", side_effect=OSError("broken")):
            self.assertEqual(offload_host.answer({"leftovers": remote.ROOT}), {"error": "OSError: broken"})

    @unittest.skipUnless(sys.platform == "darwin", "proc_pid_rusage is macOS's")
    def test_disk_writes_count_what_a_process_has_written(self):
        script = ("import os, sys, time; stream = open(sys.argv[1], 'wb'); stream.write(os.urandom(int(sys.argv[2]))); "
                  "stream.flush(); print('written', flush=True); time.sleep(30)")
        found = {}
        for size in [4 << 20, 0]:
            child = subprocess.Popen([sys.executable, "-c", script, str(Path(self.temp.name) / f"{size}.bin"), str(size)],
                                     stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(child.stdout.readline(), "written\n")
                found[size] = offload_host.disk_writes(child.pid)
            finally:
                child.kill()
                child.communicate()
        self.assertGreaterEqual(found[4 << 20], 4 << 20)
        # Negative control: a process that wrote nothing has written less than that.
        self.assertLess(found[0], 4 << 20)
        # Another account's process, here launchd's, cannot be read without sudo.
        self.assertIsNone(offload_host.disk_writes(1))


# Two Macs' simulator runtimes on one file system, for qk remote setup --runtimes. FAKE_MAC names
# the Mac a command runs on, and FAKE_RUNTIMES/MAC holds its runtime images as simctl's storage
# holds cryptexes: NAME.asset/AssetData/Restore/BUILD.dmg, a file whose first line is the runtime
# it holds and whose size is its image's, with its lastUsedAt when it names one. An image whose record
# says unreadable is listed with another size, so no file is its image. MAC/matches.json is what
# `simctl runtime match list -j` prints there. FAKE_RUNTIMES/catalog holds what xcodebuild downloads, and
# FAKE_ADD_FAIL makes simctl refuse every image it is given. Nothing reaches the real runtimes.
# These queries only read fixture text. Answer them without starting Python for each inventory of each Mac;
# mutations below still change the actual fake images and publish their inventories afterward.
RUNTIME_QUERIES = """#!/bin/sh
store="$FAKE_RUNTIMES/$FAKE_MAC"
case "$#:$*" in
    '2:xcodebuild -version')
        if [ -f "$store/version" ]; then cat "$store/version"
        else printf 'Xcode 27.2\\nBuild version 27B48\\n'; fi ;;
    '5:simctl runtime match list -j') cat "$store/matches.json" ;;
    '4:simctl list devices -j') cat "$store/devices.json" ;;
    '4:simctl list runtimes -j')
        if [ -f "$store/runtimes.json" ]; then cat "$store/runtimes.json"
        else printf '{"runtimes": []}\\n'; fi ;;
    '4:simctl runtime list -j')
        if [ -f "$store/images.json" ]; then cat "$store/images.json"
        else printf '{}\\n'; fi ;;
    *) exec "$FAKE_RUNTIME_PYTHON" "$FAKE_RUNTIME_XCRUN" "$@" ;;
esac
"""
RUNTIME_XCRUN = """#!PYTHON
import json, os, pathlib, shutil, sys
sys.path.insert(0, os.environ["FAKE_RUNTIME_TESTS"])
from test_support.runtime_images import delete_image, inventories, write_inventory
runtimes = pathlib.Path(os.environ["FAKE_RUNTIMES"])
store, arguments = runtimes / os.environ["FAKE_MAC"], sys.argv[1:]

def install(image, record):
    target = store / f"{record['build']}.asset/AssetData/Restore/{record['build']}.dmg"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(image, target)
    write_inventory(store)

def log(name):
    with (store / name).open("a") as file: print(" ".join(arguments), file=file)

if arguments[:2] == ["xcodebuild", "-downloadPlatform"]:
    log("downloads.log")
    build = arguments[arguments.index("-buildVersion") + 1]
    offered = runtimes / "catalog" / f"{build}.asset/AssetData/Restore/{build}.dmg"
    if not offered.exists():
        print("xcodebuild: error: no such runtime is offered", file=sys.stderr)
        sys.exit(70)
    print("Downloading iOS Simulator: 100%")
    with offered.open("rb") as file: install(offered, json.loads(file.readline()))
elif arguments == ["simctl", "list", "runtimes", "-j"]:
    print(json.dumps(inventories(store)[0]))
elif arguments == ["simctl", "runtime", "list", "-j"]:
    print(json.dumps(inventories(store)[1]))
elif arguments[:3] == ["simctl", "runtime", "delete"]:
    log("deletes.log")
    try: delete_image(store, arguments[3])
    except LookupError: sys.exit(1)
elif arguments[:3] == ["simctl", "runtime", "add"]:
    log("adds.log")
    if os.environ.get("FAKE_ADD_FAIL"):
        print("simctl: the image could not be verified", file=sys.stderr)
        sys.exit(1)
    image = pathlib.Path(arguments[3])
    with image.open("rb") as file: install(image, json.loads(file.readline()))
    if "--move" in arguments: image.unlink()
else:
    sys.exit(1)
"""
# ssh to another Mac, which is another Mac. FAKE_CUT drops the connection once that many bytes
# have gone either way.
RUNTIME_SSH = """#!/bin/sh
while [ $# -gt 0 ]; do
    case "$1" in
        -o|-p|-i|-l|-F|-J) shift 2 ;;
        -*) shift ;;
        *) break ;;
    esac
done
shift
cd "$FAKE_HOME" || exit 255
if [ -n "$FAKE_CUT" ]; then
    head -c "$FAKE_CUT" | FAKE_MAC=there HOME="$FAKE_HOME" SHELL="$FAKE_SHELL" /bin/sh -c "$*" | head -c "$FAKE_CUT"
    exit
fi
FAKE_MAC=there HOME="$FAKE_HOME" SHELL="$FAKE_SHELL" exec /bin/sh -c "$*"
"""
# A runtime image's bytes in these tests, and where a copy drops the connection: past every answer,
# short of an image.
IMAGE = 1 << 20
CUT = 300000
# What each Mac held on 2026-10-26: this Mac four runtimes another Mac lacked, and another Mac
# a beta this Mac lacked.
HERE_RUNTIMES = [("iOS 26.5", "23F73"), ("iOS 27.0", "24A434"), ("iOS 27.1", "24A94401"), ("iOS 27.2", "24B5110a"),
                 ("iOS 27.2", "24B91011")]
THERE_RUNTIMES = [("iOS 27.0", "24A434"), ("iOS 27.0", "24A5423a")]
EVERY_RUNTIME = sorted(f"{name} ({build})" for name, build in {*HERE_RUNTIMES, *THERE_RUNTIMES})
XCODE = "Xcode 27.2, Build version 27B48"


class DoctorFixTests(unittest.TestCase):
    """cli.fix_hosts, the real one host_isolation keeps as FIX_HOSTS, over fakes of what it calls."""
    REPORT = {"stopped": [{"name": "Example iPhone 1", "udid": "U", "pid": 7, "reason": "stale"}], "failed": [],
              "skipped": [], "eligible": [], "kept": [], "problem": None}

    def fix(self, first, again=None, update=None, root=Path("/project"), missing=None):
        calls = []
        self.updates, self.siblings = [], []
        updating = lambda host, siblings: self.updates.append(host) or self.siblings.append(siblings) or (
            dict(update or {"state": "current", "path": "kit"}), missing)
        with patch.object(remote, "compare_hosts", return_value=again) as compare, \
                patch.object(remote, "update_there", side_effect=updating), \
                patch.object(simulator_runtimes, "match_runtimes", side_effect=lambda host, check: calls.append((host, check)) or
                             print("runtimes: progress")) as match, \
                patch.object(apple_doctor.simulator_pool, "reap_reports", return_value=[("this Mac", self.REPORT)]) as reap, \
                patch.object(apple_doctor, "delete_defaults", return_value=["removed: U iPhone 17"]), \
                contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            fixed = host_isolation.FIX_HOSTS(root, first)
        return fixed, calls, compare, reap, output.getvalue(), error.getvalue()

    def test_differing_runtimes_are_evened_out_and_compared_again(self):
        first = {"host": "fake", "remote": {}, "errors": ["the simulator runtimes differ"], "runtimesDiffer": True}
        fixed, calls, compare, reap, output, error = self.fix(first, {"host": "fake", "remote": {}, "errors": []})
        self.assertEqual(calls, [("fake", False)])
        self.assertEqual(compare.call_count, 1)
        self.assertEqual(fixed["errors"], [])
        self.assertNotIn("runtimesDiffer", fixed)
        # Its progress is on standard error, so standard output stays doctor's JSON.
        self.assertEqual((output, error), ("", "runtimes: progress\n"))
        reap.assert_called_once_with(None, Path("/project"), dry_run=False, here=False, stop_leftovers=False)
        self.assertEqual(len(fixed["reaped"]), 1)
        self.assertIn("on this Mac, stopped Example iPhone 1 (U), PID 7: stale", fixed["reaped"][0])
        self.assertEqual(fixed["deletedDefaults"], ["removed: U iPhone 17"])

    def test_matching_runtimes_change_nothing_and_an_unreached_farm_mac_is_not_reaped(self):
        first = {"host": "fake", "errors": [], "unchecked": ["fake, which cannot be reached"]}
        fixed, calls, compare, reap, _, _ = self.fix(first)
        self.assertEqual((calls, compare.call_count), ([], 0))
        reap.assert_called_once_with(None, Path("/project"), dry_run=False, here=True, stop_leftovers=False)
        # Nor is its toolkit checkout updated.
        self.assertEqual(self.updates, [])
        self.assertNotIn("toolkitCheckout", fixed)

    def test_the_farm_macs_toolkit_checkout_is_updated_and_one_left_as_it_is_is_an_error(self):
        first = lambda: {"host": "fake", "remote": {}, "errors": [], "unchecked": []}
        fixed, _, _, _, _, error = self.fix(first())
        self.assertEqual((self.updates, fixed["errors"], fixed["toolkitCheckout"]["state"]), (["fake"], [], "current"))
        fixed, _, _, _, _, error = self.fix(first(), update={"state": "updated", "path": "kit", "head": "a" * 40,
                                                             "to": "b" * 40, "behind": 3})
        said = f"updated fake's toolkit checkout ~/kit from {'a' * 12} to {'b' * 12}, 3 commits of origin/main"
        self.assertEqual((fixed["errors"], fixed["toolkitCheckout"]["said"]), ([], said))
        self.assertIn(said, error)
        for found in [{"state": "left", "path": "kit", "head": "a" * 40, "reason": "it is on branch x, not main"},
                      {"state": "failed", "path": "kit", "reason": "fetching origin's main failed: no route"},
                      {"state": "missing", "path": "kit", "reason": "there is no git checkout at ~/kit"}]:
            with self.subTest(found["state"]):
                fixed, _, _, _, _, _ = self.fix(first(), update=found)
                self.assertEqual(len(fixed["errors"]), 1, fixed)
                self.assertIn(f"left fake's toolkit checkout ~/kit", fixed["errors"][0])
                self.assertIn(found["reason"], fixed["errors"][0])
        fixed, _, _, _, _, _ = self.fix(first(), update={"state": "unchecked", "reason": "fake did not answer"})
        self.assertEqual(fixed["errors"], [])
        self.assertEqual(fixed["unchecked"], ["fake's own toolkit checkout, which it did not report: fake did not answer"])
        # A project that lists no plugin folder asks after none.
        self.assertEqual(self.siblings, [[]])

    def test_a_plugin_folder_the_farm_mac_has_no_checkout_of_is_an_error_naming_the_clone(self):
        # As on 2026-11-13 (#117): plugins load from ../example-tools, which another Mac lacked.
        base = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, base, True)
        project, kit, other = base / "Example", base / "example-tools", base / "local-only"
        project.mkdir()
        (project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example", "plugins": [
            {"module": "example_tools.queuekeeper_plugin", "path": "../example-tools/src/python"},
            {"module": "local_only.plugin", "path": "../local-only/src"}]}))
        url = "https://github.com/example/example-tools.git"
        for checkout, origin in [(kit, url), (other, str(base / "elsewhere"))]:
            checkout.mkdir()
            git(checkout, "init", "--quiet")
            git(checkout, "remote", "add", "origin", origin)
        first = lambda: {"host": "fake", "remote": {}, "errors": [], "unchecked": []}
        fixed, _, _, _, _, _ = self.fix(first(), root=project, missing=["example-tools", "local-only"])
        self.assertEqual(self.siblings, [["example-tools", "local-only"]])
        self.assertEqual(len(fixed["errors"]), 2, fixed)
        self.assertIn("fake has no checkout of example-tools in its configured checkout directory", fixed["errors"][0])
        self.assertIn(f'git clone {url} "${{QUEUEKEEPER_CHECKOUTS_DIR:-$HOME/Development}}/"example-tools', fixed["errors"][0])
        self.assertIn("so every lane sent there fails to load it", fixed["errors"][0])
        # An origin that is a path on this Mac names nothing there, so the clone is described, not given.
        self.assertIn(f'git clone of the repository this Mac\'s {other} comes from, into "${{QUEUEKEEPER_CHECKOUTS_DIR:-$HOME/Development}}/"local-only',
                      fixed["errors"][1])
        # Every checkout there: nothing is said.
        fixed, _, _, _, _, _ = self.fix(first(), root=project, missing=[])
        self.assertEqual((fixed["errors"], fixed["unchecked"]), ([], []))
        # Another Mac that did not say is unchecked, as is one not reached or not configured: never an error.
        fixed, _, _, _, _, _ = self.fix(first(), root=project, update={"state": "unchecked", "reason": "no answer"})
        self.assertEqual(fixed["errors"], [])
        self.assertIn("whether fake has its own checkout of example-tools, local-only", fixed["unchecked"][0])
        for host, why in [("fake", "fake did not answer the comparison"), (None, "none is configured")]:
            with self.subTest(host=host):
                fixed, _, _, _, _, _ = self.fix({"host": host, "errors": [], "unchecked": []}, root=project)
                self.assertEqual((fixed["errors"], self.updates), ([], []))
                self.assertEqual(fixed["unchecked"], [
                    "whether another Mac has its own checkout of example-tools, local-only, beside the "
                    f"project's checkout for its plugins to load from, which was not asked since {why}"])

    def test_every_test_gets_a_doctor_that_changes_neither_mac(self):
        self.assertIsNot(cli.fix_hosts, host_isolation.FIX_HOSTS)
        with patch.object(simulator_runtimes, "match_runtimes") as match, patch.object(apple_doctor.simulator_pool, "reap_reports") as reap, \
                patch.object(apple_doctor, "delete_defaults") as defaults:
            self.assertEqual(cli.fix_hosts(Path("/project"), {"errors": [], "runtimesDiffer": True}),
                             {"errors": [], "reaped": [], "deletedDefaults": []})
        for fake in (match, reap, defaults): fake.assert_not_called()

    def test_doctor_deletes_only_xcodes_shut_down_unused_defaults_and_records_each(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, True)
        runtime = "com.apple.CoreSimulator.SimRuntime.iOS-27-2"
        default, booted, member = (str(uuid.uuid4()).upper() for _ in range(3))
        listing = {"devices": {runtime: [
            {"udid": default, "name": "iPhone 17", "state": "Shutdown", "isAvailable": True},
            {"udid": booted, "name": "iPhone 17 Pro", "state": "Booted", "isAvailable": True},
            {"udid": member, "name": "Example iPhone 1", "state": "Shutdown", "isAvailable": True}]}}
        host = lambda: apple_disk.Host(home=home, development=home / "Development", now=time.time(), min_idle=0,
                                        processes=[], simulators=listing, default_devices=frozenset({default, booted}))
        calls = []
        def run(command, **options):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")
        with patch.object(apple_disk.Host, "current", side_effect=lambda *arguments: host()):
            said = apple_doctor.delete_defaults(run=run)
        # The booted default and the device in no pool stay; only the shut-down default goes.
        self.assertEqual(calls, [["xcrun", "simctl", "delete", default]])
        self.assertIn(f"removed: {default} iPhone 17 (iOS-27-2)", said)
        ledger = json.loads(disk_module.ledger_path(home).read_text().splitlines()[0])
        self.assertEqual((ledger["path"], ledger["outcome"]), (f"{default} iPhone 17 (iOS-27-2)", "removed"))


class RemoteRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name).resolve()
        # Another Mac's home and this Mac's, each with the staging folder a copy to it uses.
        self.home, self.local = base / "second-mac-home", base / "home"
        self.home.mkdir()
        self.local.mkdir()
        self.staging = {"here": self.local / remote.LOCAL_RUNTIME_STAGING, "there": self.home / remote.RUNTIME_STAGING}
        tools = base / "bin"
        tools.mkdir()
        for name, text in [("ssh", RUNTIME_SSH), ("login-shell", FAKE_SHELL),
                           ("xcrun", RUNTIME_QUERIES),
                           ("runtime-xcrun", RUNTIME_XCRUN.replace("PYTHON", sys.executable, 1)),
                           ("xcode-select", '#!/bin/sh\n[ "$1" = -p ] && echo "$FAKE_DEVELOPER"\n')]:
            (tools / name).write_text(text)
            host_isolation.executable(tools / name)
        (tools / "python3").symlink_to(sys.executable)
        # No test here puts a process on either Mac, so neither lists this host's real ones, which a gate's loaded
        # build Mac took seconds to list each of the 9 times a test asks (vocaro/queuekeeper#493).
        fake_census(tools, home=base / "no-mac")
        self.runtimes = base / "runtimes"
        for mac in ("here", "there", "catalog"): (self.runtimes / mac).mkdir(parents=True)
        self.developer = base / "Xcode.app/Contents/Developer"
        self.developer.mkdir(parents=True)
        self.project = base / "example"
        self.project.mkdir()
        (self.project / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Example"}))
        self.environment = patch.dict(os.environ, {
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "FAKE_HOME": str(self.home), "HOME": str(self.local),
            "FAKE_SHELL": str(tools / "login-shell"), "FAKE_RUNTIMES": str(self.runtimes), "FAKE_MAC": "here",
            "FAKE_DEVELOPER": str(self.developer), "FAKE_RUNTIME_PYTHON": sys.executable,
            "FAKE_RUNTIME_TESTS": str(Path(__file__).resolve().parents[1]),
            "FAKE_RUNTIME_XCRUN": str(tools / "runtime-xcrun")})
        self.environment.start()
        farm_fixture.use(self, "fake")
        for name in ("DEVELOPER_DIR", "FAKE_CUT", "FAKE_ADD_FAIL"): os.environ.pop(name, None)
        # The real volumes' free space decides nothing here; the space test sets its own margin.
        self.patches = [patch.object(remote, "developer_directory", return_value=str(self.developer)),
                        patch.object(simulator_runtimes, "RUNTIME_MARGIN", 0)]
        for item in self.patches: item.start()

    def tearDown(self):
        for item in self.patches: item.stop()
        self.environment.stop()
        self.temp.cleanup()

    def image(self, mac, name, build, **record):
        """An image of the runtime NAME (BUILD) in a Mac's store, or the catalog's."""
        path = self.runtimes / mac / f"{build}.asset/AssetData/Restore/{build}.dmg"
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"name": name, "build": build, **record}).encode() + b"\n"
        path.write_bytes(line + build.encode().ljust(IMAGE - len(line), b"\0"))
        write_inventory(self.runtimes / mac)
        return path

    def give(self, mac, runtimes):
        for name, build in runtimes: self.image(mac, name, build)

    def held(self, mac):
        """The runtimes in a Mac's store, as simctl lists them."""
        found = []
        for path in (self.runtimes / mac).glob("*.asset/AssetData/Restore/*.dmg"):
            with path.open("rb") as file: record = json.loads(file.readline())
            found.append(f"{record['name']} ({record['build']})")
        return sorted(found)

    def logged(self, mac, name):
        path = self.runtimes / mac / name
        return path.read_text().splitlines() if path.exists() else []

    def staged(self, mac):
        """What a copy left in the Mac's staging folder, but the lock."""
        folder = self.staging[mac]
        return sorted(path.name for path in folder.iterdir() if path.name != ".lock") if folder.exists() else []

    def qk(self, *arguments):
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            status = cli.main(["--project", str(self.project), "remote", "setup", "--host", "fake", "--runtimes",
                               *arguments])
        return status, output.getvalue(), error.getvalue()

    def same(self, runtimes):
        return (f"runtimes: this Mac and fake list the same {len(runtimes)} runtimes of {XCODE} at {self.developer}: "
                f"{', '.join(runtimes)}")

    def test_matching_macs_need_nothing(self):
        self.give("here", THERE_RUNTIMES)
        self.give("there", THERE_RUNTIMES)
        status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        self.assertEqual(output.strip(), self.same(["iOS 27.0 (24A434)", "iOS 27.0 (24A5423a)"]))
        self.assertEqual(self.logged("here", "adds.log") + self.logged("there", "adds.log"), [])
        # What an earlier copy left staged, as a reboot leaves it, the next run removes on the Macs.
        for mac in ("here", "there"): (self.staging[mac] / "24A5423a.dmg.partial").write_bytes(b"part")
        status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        for side in ("this Mac", "fake"):
            self.assertIn(f"runtimes: removed 24A5423a.dmg.partial, which an earlier copy left staged on {side}", output)
        self.assertEqual((self.staged("here"), self.staged("there")), ([], []))

    def test_a_runtime_only_here_is_copied_there_and_added(self):
        self.give("here", [("iOS 27.0", "24A434"), ("iOS 27.1", "24A94401")])
        self.give("there", [("iOS 27.0", "24A434")])
        status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        for line in ["runtimes: iOS 27.1 (24A94401), 0.0 GiB: copying from this Mac to fake",
                     "runtimes: iOS 27.1 (24A94401): 0.0 GiB of 0.0 GiB copied",
                     "runtimes: iOS 27.1 (24A94401): added on fake",
                     self.same(["iOS 27.0 (24A434)", "iOS 27.1 (24A94401)"])]:
            self.assertIn(line, output)
        self.assertTrue(output.strip().endswith(self.same(["iOS 27.0 (24A434)", "iOS 27.1 (24A94401)"])), output)
        # Added from another Mac's staging folder with --move, which leaves no second copy there.
        self.assertEqual(self.logged("there", "adds.log"),
                         [f"simctl runtime add {self.staging['there'] / '24A94401.dmg'} --move"])
        self.assertEqual(self.staged("there"), [])
        self.assertEqual(self.held("there"), self.held("here"))

    def test_a_runtime_only_there_is_copied_here_and_added(self):
        self.give("here", [("iOS 27.0", "24A434")])
        self.give("there", THERE_RUNTIMES)
        status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        self.assertIn("runtimes: iOS 27.0 (24A5423a), 0.0 GiB: copying from fake to this Mac", output)
        self.assertIn("runtimes: iOS 27.0 (24A5423a): added on this Mac", output)
        self.assertEqual(self.logged("here", "adds.log"),
                         [f"simctl runtime add {self.staging['here'] / '24A5423a.dmg'} --move"])
        self.assertEqual(self.staged("here"), [])
        self.assertEqual(self.held("here"), ["iOS 27.0 (24A434)", "iOS 27.0 (24A5423a)"])

    def test_both_directions_at_once_give_both_macs_the_union_and_delete_nothing(self):
        self.give("here", HERE_RUNTIMES)
        self.give("there", THERE_RUNTIMES)
        status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        self.assertEqual(output.count("added on fake"), 4, output)
        self.assertEqual(output.count("added on this Mac"), 1, output)
        self.assertTrue(output.strip().endswith(self.same(EVERY_RUNTIME)), output)
        self.assertEqual((self.held("here"), self.held("there")), (EVERY_RUNTIME, EVERY_RUNTIME))
        # Each copy is its source's image, byte for byte.
        for mac, other, build in [("there", "here", "24B5110a"), ("here", "there", "24A5423a")]:
            path = f"{build}.asset/AssetData/Restore/{build}.dmg"
            self.assertEqual((self.runtimes / mac / path).read_bytes(), (self.runtimes / other / path).read_bytes())
        self.assertEqual((self.staged("here"), self.staged("there")), ([], []))
        # Run again, there is nothing to do.
        status, output, error = self.qk()
        self.assertEqual((status, output.strip()), (0, self.same(EVERY_RUNTIME)), output + error)

    def devices(self, mac, runtimes, defaults=(), booted=()):
        """A Mac's simulators, as {runtime name: [device name]}; those named in defaults are Xcode's defaults,
        and those in booted are running."""
        identifier = lambda name: "com.apple.CoreSimulator.SimRuntime." + name.replace(" ", "-").replace(".", "-")
        listing, chosen = {}, {}
        for name, names in runtimes.items():
            for device in names:
                udid = str(uuid.uuid4()).upper()
                listing.setdefault(identifier(name), []).append(
                    {"name": device, "udid": udid, "state": "Booted" if device in booted else "Shutdown"})
                if device in defaults: chosen.setdefault(identifier(name), {})[device] = udid
        (self.runtimes / mac / "devices.json").write_text(json.dumps({"devices": listing}))
        sets = (self.local if mac == "here" else self.home) / "Library/Developer/CoreSimulator/Devices"
        sets.mkdir(parents=True, exist_ok=True)
        with open(sets / "device_set.plist", "wb") as handle: plistlib.dump({"DefaultDevices": chosen}, handle)

    def test_a_runtime_nothing_but_xcodes_defaults_uses_is_deleted_from_the_mac_that_has_it(self):
        # As on 2026-11-03: only another Mac had iOS 26.5, with no pool member on it.
        self.give("here", [("iOS 27.0", "24A434")])
        self.give("there", [("iOS 26.5", "23F73"), ("iOS 27.0", "24A434")])
        self.devices("here", {"iOS 27.0": ["Example iPhone 1"]})
        self.devices("there", {"iOS 26.5": ["iPhone 17"], "iOS 27.0": ["Example iPhone 1"]}, defaults={"iPhone 17"})
        status, output, error = self.qk("--check")
        self.assertEqual(status, 1, output + error)
        self.assertIn("runtimes: iOS 26.5 (23F73), 0.0 GiB: would be deleted from fake, where no simulator but Xcode's "
                      "defaults uses it", output)
        self.assertEqual(self.held("there"), ["iOS 26.5 (23F73)", "iOS 27.0 (24A434)"])
        status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        self.assertIn("runtimes: iOS 26.5 (23F73): deleted from fake", output)
        self.assertTrue(output.strip().endswith(self.same(["iOS 27.0 (24A434)"])), output)
        self.assertEqual(self.logged("there", "deletes.log"), ["simctl runtime delete 23F73"])
        # Nothing was copied either way, and this Mac kept what it had.
        self.assertEqual(self.logged("here", "adds.log") + self.logged("there", "adds.log"), [])
        self.assertEqual((self.held("here"), self.held("there")), (["iOS 27.0 (24A434)"], ["iOS 27.0 (24A434)"]))

    def test_a_runtime_only_here_that_nothing_uses_is_deleted_here(self):
        self.give("here", [("iOS 26.5", "23F73"), ("iOS 27.0", "24A434")])
        self.give("there", [("iOS 27.0", "24A434")])
        for mac in ("here", "there"): self.devices(mac, {"iOS 27.0": ["Example iPhone 1"]})
        status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        self.assertIn("runtimes: iOS 26.5 (23F73): deleted from this Mac", output)
        self.assertEqual(self.logged("here", "deletes.log"), ["simctl runtime delete 23F73"])
        self.assertEqual(self.held("here"), ["iOS 27.0 (24A434)"])

    def test_a_runtime_a_simulator_uses_is_copied_and_never_deleted(self):
        # The negative controls: a pool member on it, or simulators that cannot be listed, keep it.
        for case, listed in [("used", True), ("unlisted", False)]:
            with self.subTest(case):
                for mac in ("here", "there"): shutil.rmtree(self.runtimes / mac)
                for mac in ("here", "there"): (self.runtimes / mac).mkdir()
                self.give("here", [("iOS 27.0", "24A434")])
                self.give("there", [("iOS 26.5", "23F73"), ("iOS 27.0", "24A434")])
                if listed: self.devices("there", {"iOS 26.5": ["Example iPhone 1", "iPhone 17"]}, defaults={"iPhone 17"})
                status, output, error = self.qk()
                self.assertEqual(status, 0, output + error)
                self.assertIn("runtimes: iOS 26.5 (23F73): added on this Mac", output)
                self.assertEqual(self.logged("there", "deletes.log"), [])
                self.assertEqual(self.held("there"), ["iOS 26.5 (23F73)", "iOS 27.0 (24A434)"])
                self.assertEqual(self.held("here"), self.held("there"))

    def test_a_delete_checks_the_runtimes_users_again_first(self):
        # A pool member made on the runtime after the plan keeps it: delete_runtime reads its users again.
        self.give("here", [("iOS 26.5", "23F73")])
        self.devices("here", {"iOS 26.5": ["Example iPhone 1"]})
        self.assertEqual(runtime_host.delete_runtime(str(self.developer), "23F73"), "Example iPhone 1 uses it")
        self.devices("here", {"iOS 26.5": ["iPhone 17"]}, defaults={"iPhone 17"})
        self.assertIsNone(runtime_host.delete_runtime(str(self.developer), "23F73"))
        self.assertEqual(self.held("here"), [])
        self.assertEqual(runtime_host.delete_runtime(str(self.developer), "23F73"), "simctl lists 0 images of 23F73")

    def test_no_runtime_is_deleted_while_a_simulator_runs(self):
        # vocaro/queuekeeper#154: deleting two unused runtimes crashed the launch host under a gate's simulators
        # on another runtime, so a running simulator on any runtime keeps every runtime of its Mac.
        refusal = ("1 simulator is running (Example iPhone 2, Booted), and deleting any runtime can crash the launch "
                   "host every simulator shares; run it again once none is running")
        self.give("here", [("iOS 26.5", "23F73"), ("iOS 27.0", "24A434")])
        self.devices("here", {"iOS 27.0": ["Example iPhone 1", "Example iPhone 2"]}, booted={"Example iPhone 2"})
        self.assertEqual(runtime_host.delete_runtime(str(self.developer), "23F73"), refusal)
        self.assertEqual(self.logged("here", "deletes.log"), [])
        # Another Mac refuses the same way, and the run says so and reports the difference left.
        shutil.rmtree(self.runtimes / "here")
        (self.runtimes / "here").mkdir()
        self.give("here", [("iOS 27.0", "24A434")])
        self.give("there", [("iOS 26.5", "23F73"), ("iOS 27.0", "24A434")])
        self.devices("here", {"iOS 27.0": ["Example iPhone 1"]})
        self.devices("there", {"iOS 27.0": ["Example iPhone 1", "Example iPhone 2"]}, booted={"Example iPhone 2"})
        status, output, error = self.qk()
        self.assertEqual(status, 1, output + error)
        self.assertIn(f"runtimes: iOS 26.5 (23F73): not deleted from fake: {refusal}", output)
        self.assertEqual(self.logged("there", "deletes.log"), [])
        self.assertEqual(self.held("there"), ["iOS 26.5 (23F73)", "iOS 27.0 (24A434)"])
        # Once it is shut down, the same run deletes the runtime.
        self.devices("there", {"iOS 27.0": ["Example iPhone 1", "Example iPhone 2"]})
        status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.logged("there", "deletes.log"), ["simctl runtime delete 23F73"])

    # historical issue 190: builds no real record or pin names, since another Mac's side reads this Mac's
    # account record and legacy records as they are.
    CHOSEN, OLD = ("iOS 27.0", "24Z434"), ("iOS 27.0", "24Z5423a")

    def users(self, pinned=(), recorded=frozenset()):
        """Each of this Mac's images' build: (users, supersededBy), with the device records naming recorded."""
        with patch.object(runtime_host, "recorded_builds", return_value=recorded):
            return {image["build"]: (image["users"], image["supersededBy"])
                    for image in runtime_host.images(str(self.developer), pinned)}

    def choose(self, mac, *builds):
        """simctl's match list on a Mac: an SDK choosing each of builds."""
        (self.runtimes / mac / "matches.json").write_text(json.dumps(
            {f"iphoneos27.{index}": {"chosenRuntimeBuild": build} for index, build in enumerate(builds)}))

    def test_a_superseded_build_has_no_users_and_the_build_simctl_chooses_keeps_them(self):
        # As on 2026-11-05: worker's 30 simulators on iOS-27-0 ran 24A434, and 24A5423a counted as used.
        self.give("here", [self.CHOSEN, self.OLD])
        self.devices("here", {"iOS 27.0": ["Example iPhone 1", "Example iPhone 2"]})
        users = ["Example iPhone 1", "Example iPhone 2"]
        # Negative control: when neither simctl's choice nor a use shows the build, both keep the users.
        self.assertEqual(self.users(), {"24Z434": (users, None), "24Z5423a": (users, None)})
        self.choose("here", "24Z434")
        self.assertEqual(self.users(), {"24Z434": (users, None), "24Z5423a": ([], "24Z434")})
        # The SDK's choice outranks a later use of the other build.
        self.image("here", *self.OLD, lastUsedAt="2026-11-04T10:00:00Z")
        self.image("here", *self.CHOSEN, lastUsedAt="2026-10-01T10:00:00Z")
        self.assertEqual(self.users()["24Z5423a"], ([], "24Z434"))
        # Two builds that simctl both chooses, for two SDKs, leave the choice unknown.
        self.choose("here", "24Z434", "24Z5423a")
        self.assertEqual(self.users(), {"24Z434": (users, None), "24Z5423a": (users, None)})
        # Simulators that cannot be listed leave every build's users unknown, a superseded one's too.
        self.choose("here", "24Z434")
        (self.runtimes / "here/devices.json").unlink()
        self.assertEqual(self.users(), {"24Z434": (None, None), "24Z5423a": (None, "24Z434")})

    def test_without_simctls_choice_the_build_used_last_supersedes_the_others(self):
        self.give("here", [self.CHOSEN])
        self.image("here", *self.OLD, lastUsedAt="2026-10-01T10:00:00.25Z")
        self.devices("here", {"iOS 27.0": ["Example iPhone 1"]})
        # A build never used, as 24A5423a was, loses to one used once: here the old one was the one used.
        self.assertEqual(self.users(), {"24Z434": ([], "24Z5423a"), "24Z5423a": (["Example iPhone 1"], None)})
        # A later use, in a stamp Python 3.9 reads only once rewritten, makes the other build the choice.
        self.image("here", *self.CHOSEN, lastUsedAt="2026-11-04T10:00:00.1234567+0000")
        self.assertEqual(self.users(), {"24Z434": (["Example iPhone 1"], None), "24Z5423a": ([], "24Z434")})
        # Two builds used at the same moment leave the choice unknown.
        self.image("here", *self.CHOSEN, lastUsedAt="2026-10-01T10:00:00.250Z")
        self.assertEqual(self.users(), {"24Z434": (["Example iPhone 1"], None),
                                        "24Z5423a": (["Example iPhone 1"], None)})
        # One build of an identifier supersedes nothing.
        delete_image(self.runtimes / "here", "24Z434")
        self.assertEqual(self.users(), {"24Z5423a": (["Example iPhone 1"], None)})

    def test_a_stamp_reads_alike_on_python_3_9(self):
        expected = datetime(2026, 11, 4, 10, 0, 0, 123456, tzinfo=timezone.utc).timestamp()
        for stamp in ("2026-11-04T10:00:00.1234567Z", "2026-11-04T10:00:00.123456+00:00",
                      "2026-11-04T02:00:00.123456-0800"):
            self.assertAlmostEqual(runtime_host.used_at(stamp), expected, places=5, msg=stamp)
        for stamp in (None, "", "yesterday", "2026-13-04T10:00:00Z"): self.assertIsNone(runtime_host.used_at(stamp))

    def test_a_pinned_superseded_build_keeps_its_users(self):
        self.give("here", [self.CHOSEN, self.OLD])
        self.devices("here", {"iOS 27.0": ["Example iPhone 1"]})
        self.choose("here", "24Z434")
        kept = {"24Z434": (["Example iPhone 1"], None), "24Z5423a": (["Example iPhone 1"], "24Z434")}
        # The caller's pins (disk.pinned_builds), a build a device record names, and a record that cannot be read.
        self.assertEqual(self.users(pinned=("24Z5423a",)), kept)
        self.assertEqual(self.users(recorded={"runtimeBuild", "24Z5423a"}), kept)
        self.assertEqual(self.users(recorded=None), kept)
        # Negative control: a pin or record naming another build leaves the superseded build unused.
        self.assertEqual(self.users(pinned=("24Z434",), recorded={"24B8117"})["24Z5423a"], ([], "24Z434"))
        # delete_runtime reads the same users again, so a pin keeps it there too.
        with patch.object(runtime_host, "recorded_builds", return_value=set()):
            self.assertEqual(runtime_host.delete_runtime(str(self.developer), "24Z5423a", ("24Z5423a",)),
                             "Example iPhone 1 uses it")
            self.assertEqual(self.held("here"), ["iOS 27.0 (24Z434)", "iOS 27.0 (24Z5423a)"])
            self.assertEqual(runtime_host.delete_runtime(str(self.developer), "24Z434"), "Example iPhone 1 uses it")
            self.assertIsNone(runtime_host.delete_runtime(str(self.developer), "24Z5423a"))
        self.assertEqual(self.held("here"), ["iOS 27.0 (24Z434)"])
        self.assertEqual(self.logged("here", "deletes.log"), ["simctl runtime delete 24Z5423a"])

    def test_device_records_name_builds_as_disk_reads_them(self):
        self.assertEqual(runtime_host.LEGACY_RECORDS, devices.LEGACY)
        record = self.local / "record.json"
        record.write_text(json.dumps({"devices": {"x": {"runtimeBuild": "24Z5423a"},
                                                  "y": {"template": {"installedBuilds": ["24Z9999"]}}}}))
        account = type("Account", (), {"pw_dir": str(self.local / "account")})
        with patch.dict(os.environ, {"QUEUEKEEPER_DEVICE_RECORD": str(record)}), \
                patch.object(runtime_host, "LEGACY_RECORDS", str(self.local / "none-*.json")), \
                patch.object(runtime_host.pwd, "getpwuid", return_value=account):
            found = runtime_host.recorded_builds()
            self.assertIn("24Z5423a", found)
            # The census of a warmed template's installed builds pins nothing (disk.recorded_builds).
            self.assertNotIn("24Z9999", found)
            record.write_text("not json 24Z7777")
            self.assertIn("24Z7777", runtime_host.recorded_builds())
            record.unlink()
            self.assertEqual(runtime_host.recorded_builds(), set())
            record.mkdir()
            self.assertIsNone(runtime_host.recorded_builds())

    def test_a_superseded_build_only_one_mac_lists_is_deleted_there_unless_the_toolkit_pins_it(self):
        # historical issue 190: another Mac's copy of a superseded build goes, as qk disk's does here, and
        # the pins this Mac's toolkit names reach another Mac in the request.
        for pinned in (False, True):
            with self.subTest(pinned=pinned):
                for mac in ("here", "there"):
                    shutil.rmtree(self.runtimes / mac)
                    (self.runtimes / mac).mkdir()
                self.give("here", [self.CHOSEN])
                self.give("there", [self.CHOSEN, self.OLD])
                for mac in ("here", "there"): self.devices(mac, {"iOS 27.0": ["Example iPhone 1"]})
                self.choose("there", "24Z434")
                pins = {"24Z5423a": "named by a test pin"} if pinned else {}
                with patch.object(apple_disk, "pinned_builds", return_value=pins):
                    status, output, error = self.qk()
                self.assertEqual(status, 0, output + error)
                if pinned:
                    self.assertIn("runtimes: iOS 27.0 (24Z5423a): added on this Mac", output)
                    self.assertEqual(self.logged("there", "deletes.log"), [])
                    self.assertEqual(self.held("here"), ["iOS 27.0 (24Z434)", "iOS 27.0 (24Z5423a)"])
                else:
                    self.assertIn("deleting from fake, where no simulator but Xcode's defaults uses it: its "
                                  "identifier's simulators run 24Z434", output)
                    self.assertIn("runtimes: iOS 27.0 (24Z5423a): deleted from fake", output)
                    self.assertEqual(self.logged("there", "deletes.log"), ["simctl runtime delete 24Z5423a"])
                    self.assertEqual(self.held("there"), ["iOS 27.0 (24Z434)"])
                    self.assertEqual(self.logged("here", "adds.log"), [])

    def test_check_says_what_it_would_do_and_changes_nothing(self):
        self.give("here", HERE_RUNTIMES)
        self.give("there", THERE_RUNTIMES)
        status, output, error = self.qk("--check")
        self.assertEqual(status, 1, output + error)
        for runtime in ["iOS 26.5 (23F73)", "iOS 27.1 (24A94401)", "iOS 27.2 (24B5110a)", "iOS 27.2 (24B91011)"]:
            self.assertIn(f"runtimes: {runtime}, 0.0 GiB: would be copied from this Mac to fake, which has ", output)
        self.assertIn("runtimes: iOS 27.0 (24A5423a), 0.0 GiB: would be copied from fake to this Mac, which has ", output)
        self.assertIn("runtimes: 5 runtime(s) differ; `qk remote setup --runtimes` or `qk doctor` evens them out",
                      output)
        self.assertNotIn("copying", output)
        self.assertEqual((self.held("here"), self.held("there")),
                         (sorted(f"{n} ({b})" for n, b in HERE_RUNTIMES), sorted(f"{n} ({b})" for n, b in THERE_RUNTIMES)))
        self.assertEqual(self.logged("here", "adds.log") + self.logged("there", "adds.log"), [])
        # Not even a staging folder or the lock is made.
        self.assertFalse(self.staging["here"].exists())
        self.assertFalse(self.staging["there"].exists())

    def test_a_copy_that_fails_adds_nothing_and_leaves_nothing_staged(self):
        self.give("here", [("iOS 27.0", "24A434"), ("iOS 27.1", "24A94401")])
        self.give("there", THERE_RUNTIMES)
        before = (self.held("here"), self.held("there"))
        for failure, variables, lines in [
                ("dropped", {"FAKE_CUT": str(CUT)},
                 [f"runtimes: iOS 27.1 (24A94401): not added on fake: received {CUT} of its {IMAGE} bytes; nothing of it "
                  "stays staged there",
                  f"runtimes: iOS 27.0 (24A5423a): not added on this Mac: received {CUT} of its {IMAGE} bytes; nothing of "
                  "it stays staged there"]),
                ("refused", {"FAKE_ADD_FAIL": "1"},
                 ["runtimes: iOS 27.1 (24A94401): not added on fake: simctl runtime add exited 1: simctl: the image "
                  "could not be verified; nothing of it stays staged there",
                  "runtimes: iOS 27.0 (24A5423a): not added on this Mac: simctl runtime add exited 1: simctl: the image "
                  "could not be verified; nothing of it stays staged there"])]:
            with self.subTest(failure), patch.dict(os.environ, variables):
                status, output, error = self.qk()
                self.assertEqual(status, 1, output + error)
                for line in lines: self.assertIn(line, output)
                self.assertIn(f"runtimes: the runtimes of {XCODE} at {self.developer} still differ: only this Mac has "
                              "iOS 27.1 (24A94401); only fake has iOS 27.0 (24A5423a)", output)
                self.assertEqual((self.held("here"), self.held("there")), before)
                self.assertEqual((self.staged("here"), self.staged("there")), ([], []))
        # Only the refused images reached simctl: a dropped copy was never added.
        self.assertEqual(len(self.logged("here", "adds.log") + self.logged("there", "adds.log")), 2)

    def test_a_stop_during_a_copy_adds_nothing_and_leaves_nothing_staged(self):
        def stopping(runtime, size):
            def report(done):
                if done >= size // 2: raise processes.Interrupted(signal.SIGTERM, f"while copying {runtime}")
            return report
        # Small reads, so the stop comes halfway through the image.
        with patch.object(remote, "SEND_CHUNK", 1 << 16), patch.object(runtime_host, "CHUNK", 1 << 16), \
                patch.object(simulator_runtimes, "reporter", stopping):
            for direction, here, there in [("to another Mac", [("iOS 27.1", "24A94401")], []),
                                           ("from another Mac", [], [("iOS 27.0", "24A5423a")])]:
                with self.subTest(direction):
                    for mac, runtimes in [("here", here), ("there", there)]:
                        shutil.rmtree(self.runtimes / mac)
                        (self.runtimes / mac).mkdir()
                        self.give(mac, runtimes)
                    with self.assertRaises(processes.Interrupted):
                        self.qk()
                    self.assertEqual(self.held("here") + self.held("there"), [f"{n} ({b})" for n, b in here + there])
                    self.assertEqual((self.staged("here"), self.staged("there")), ([], []))
        self.assertEqual(self.logged("here", "adds.log") + self.logged("there", "adds.log"), [])

    def test_a_copy_that_would_leave_too_little_free_space_is_refused_before_it_starts(self):
        self.give("here", [("iOS 27.0", "24A434"), ("iOS 27.1", "24A94401")])
        self.give("there", THERE_RUNTIMES)
        with patch.object(simulator_runtimes, "RUNTIME_MARGIN", 1 << 62):
            status, output, error = self.qk("--check")
            self.assertEqual(status, 1, output + error)
            self.assertIn("runtimes: iOS 27.1 (24A94401), 0.0 GiB: would be refused on fake: ", output)
            status, output, error = self.qk()
        self.assertEqual(status, 1, output + error)
        for runtime, mac in [("iOS 27.1 (24A94401)", "fake"), ("iOS 27.0 (24A5423a)", "this Mac")]:
            self.assertIn(f"runtimes: {runtime}, 0.0 GiB: refused on {mac}: ", output)
        self.assertIn("more would leave less than the 4294967296.0 GiB it must keep free; free space there, then run it "
                      "again", output)
        self.assertNotIn("copying", output)
        self.assertIn("still differ", output)
        self.assertEqual(self.logged("here", "adds.log") + self.logged("there", "adds.log"), [])
        self.assertEqual((self.staged("here"), self.staged("there")), ([], []))

    def test_a_runtime_whose_image_cannot_be_read_is_downloaded_by_its_build(self):
        self.image("here", "iOS 27.0", "24A5423a", unreadable=True)
        status, output, error = self.qk("--check")
        self.assertEqual(status, 1, output + error)
        self.assertIn("runtimes: iOS 27.0 (24A5423a), 0.0 GiB: would be downloaded on fake, which has ", output)
        self.assertIn("free, with `xcodebuild -downloadPlatform iOS -buildVersion 24A5423a -architectureVariant arm64`, "
                      "since its image on this Mac cannot be copied: ", output)
        self.assertIn(f"/24A5423a.asset/AssetData holds no single disk image of its {IMAGE + 1} bytes", output)
        # Apple no longer offers the build: the download fails, and the runtime stays on this Mac only.
        status, output, error = self.qk()
        self.assertEqual(status, 1, output + error)
        self.assertIn("runtimes: fake: xcodebuild: error: no such runtime is offered", output)
        self.assertIn("runtimes: iOS 27.0 (24A5423a): xcodebuild exited 70 on fake", output)
        self.assertIn("still differ: only this Mac has iOS 27.0 (24A5423a)", output)
        # It is offered.
        self.image("catalog", "iOS 27.0", "24A5423a")
        status, output, error = self.qk()
        self.assertEqual(status, 0, output + error)
        self.assertIn("runtimes: iOS 27.0 (24A5423a): downloaded on fake", output)
        self.assertEqual(self.held("there"), ["iOS 27.0 (24A5423a)"])
        self.assertEqual(self.logged("there", "downloads.log"),
                         ["xcodebuild -downloadPlatform iOS -buildVersion 24A5423a -architectureVariant arm64"] * 2)

    def test_another_xcode_another_run_or_other_setup_work_is_refused_before_anything_changes(self):
        self.give("here", [("iOS 27.1", "24A94401")])
        with self.subTest("xcode"):
            (self.runtimes / "there/version").write_text("Xcode 27.1\nBuild version 27A9275\n")
            status, output, error = self.qk()
            self.assertEqual(status, 1, output + error)
            self.assertIn(f"runtimes: the Xcode at {self.developer} is {XCODE} on this Mac and Xcode 27.1, Build version "
                          "27A9275 on fake; install this Mac's Xcode at that path there first", output)
            (self.runtimes / "there/version").unlink()
        with self.subTest("another run"):
            lock = remote.runtime_lock()
            try:
                status, output, error = self.qk()
            finally:
                os.close(lock)
            self.assertEqual(status, 1, output + error)
            self.assertIn("runtimes: another `qk remote setup --runtimes` is running on this Mac", output)
        with self.subTest("formulae"):
            status, output, error = self.qk("numpy")
            self.assertEqual(status, 2, output + error)
            self.assertIn("--runtimes evens out only the simulator runtimes", error)
        with self.subTest("unreachable"):
            with patch.dict(os.environ, {"FAKE_HOME": str(self.home / "missing")}):
                status, output, error = self.qk()
            self.assertEqual(status, 1, output + error)
            self.assertIn("runtimes: fake cannot be reached", output)
        self.assertEqual(self.held("there"), [])
        self.assertEqual(self.logged("there", "adds.log"), [])

    def test_an_image_is_its_listed_file_or_the_one_its_asset_restores_at_its_size(self):
        image = self.image("here", "iOS 26.5", "23F73")
        size = image.stat().st_size
        # A disk image simctl names by its own path, as iOS 26.5's, and a cryptex by its AssetData folder.
        self.assertEqual(runtime_host.image_file({"path": str(image), "sizeBytes": size}), (str(image), None))
        self.assertEqual(runtime_host.image_file({"path": str(image.parents[1]), "sizeBytes": size}), (str(image), None))
        for record in [{"path": str(image.parents[1]), "sizeBytes": size + 1}, {"path": str(image), "sizeBytes": 1},
                       {"path": str(image.parent / "missing.dmg"), "sizeBytes": size}, {"sizeBytes": size}]:
            file, why = runtime_host.image_file(record)
            self.assertIsNone(file, record)
            self.assertTrue(why, record)


class RenamedFarmMacTests(unittest.TestCase):
    """Another Mac that macOS renamed is found again by the key known_hosts holds for its old name."""

    BROWSED = ["Browsing for _ssh._tcp.local.\n",
               "Timestamp     A/R    Flags  if Domain               Service Type         Instance Name\n",
               "11:02:14.905  Add        3  30 local.               _ssh._tcp.           Media’s MacBook Pro\n",
               "11:02:14.906  Add        3  14 local.               _ssh._tcp.           Media’s MacBook Pro\n",
               "11:02:14.907  Add        2  30 local.               _ssh._tcp.           Studio\n",
               # dns-sd pads an hour before 10 with a space (macOS 27.2, 2026-11-03).
               " 9:46:14.615  Add        2  15 local.               _ssh._tcp.           Mini\n"]

    def setUp(self):
        remote.RENAMED.clear()
        self.addCleanup(remote.RENAMED.clear)
        self.settings = {"hostname": "mac-3.local", "port": "22"}
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(remote, "ssh_settings", side_effect=lambda host: dict(self.settings)))
        stack.enter_context(patch.object(offload_host, "mac_name", return_value="Here"))
        self.error = stack.enter_context(patch("sys.stderr", new_callable=StringIO))

    def test_advertised_resolves_each_browsed_mac_once(self):
        def watch(command, seconds, until=None):
            if command[1] == "-B": return self.BROWSED
            name = {"Media’s MacBook Pro": "Mac-4", "Studio": "Here", "Mini": "Mini"}[command[2]]
            return [f"11:02:22.628  x._ssh._tcp.local. can be reached at {name}.local.:22 (interface 30)\n"]
        with patch.object(remote, "watch", side_effect=watch) as watched:
            self.assertEqual(ADVERTISED(), [("mac-4.local", "22"), ("here.local", "22"), ("mini.local", "22")])
        # One instance seen on two interfaces is resolved once.
        self.assertEqual([call.args[0][2] for call in watched.call_args_list[1:]],
                         ["Media’s MacBook Pro", "Studio", "Mini"])
        with patch.object(remote, "watch", return_value=[]):
            self.assertEqual(ADVERTISED(), [])

    def test_watch_stops_the_command_at_its_line_or_its_time(self):
        started = time.monotonic()
        found = remote.watch([sys.executable, "-c", "import time\nprint('one', flush=True)\nprint('two', flush=True)\n"
                                                    "time.sleep(60)"], stretched(10), lambda line: line.startswith("two"))
        self.assertEqual(found, ["one\n", "two\n"])
        # Fixed: the 0.5 s limit is the behavior under test; only the ceiling on both watches stretches.
        self.assertEqual(remote.watch([sys.executable, "-c", "import time; time.sleep(60)"], 0.5), [])
        self.assertLess(time.monotonic() - started, stretched(10))
        self.assertEqual(remote.watch(["/nonexistent/dns-sd"], 1), [])

    def test_the_one_mac_presenting_the_old_key_is_the_farm_mac_under_its_new_name(self):
        names = [("here.local", "22"), ("mac-3.local", "22"), ("other.local", "22"), ("mac-4.local", "22"),
                 ("mac-5.local", "2222")]
        with patch.object(remote, "advertised", return_value=names), \
                patch.object(remote, "presents", side_effect=lambda host, name, alias: name == "mac-4.local") as asked:
            self.assertEqual(remote.rediscover("fake"), "mac-4.local")
        # Neither this Mac, the old name nor another port is asked, and each is asked for the old name's key.
        self.assertEqual([call.args for call in asked.call_args_list],
                         [("fake", "other.local", "mac-3.local"), ("fake", "mac-4.local", "mac-3.local")])
        self.assertEqual(remote.moved("fake"), ["-o", "HostName=mac-4.local", "-o", "HostKeyAlias=mac-3.local"])
        self.assertEqual(remote.moved("another"), [])
        self.assertIn("fake was renamed: mac-3.local no longer reaches it, and mac-4.local", self.error.getvalue())
        self.assertIn("set `HostName mac-4.local` under `Host fake`", self.error.getvalue())
        # Every connection of this process then goes there: ssh, git's ssh and the measurement.
        with patch.object(remote.subprocess, "run") as run:
            remote.ssh("fake", "true")
        self.assertEqual(run.call_args.args[0][len(remote.SSH):len(remote.SSH) + 5],
                         ["-o", "HostName=mac-4.local", "-o", "HostKeyAlias=mac-3.local", "fake"])
        with patch.object(remote.socket, "getaddrinfo", side_effect=OSError("no")):
            self.assertEqual(remote.connection("fake")["hostname"], "mac-4.local")

    def test_a_key_set_by_host_key_alias_is_the_one_asked_for(self):
        self.settings["hostkeyalias"] = "worker"
        with patch.object(remote, "advertised", return_value=[("mac-4.local", "22")]), \
                patch.object(remote, "presents", return_value=True) as asked:
            self.assertEqual(remote.rediscover("fake"), "mac-4.local")
        self.assertEqual(asked.call_args.args, ("fake", "mac-4.local", "worker"))

    def test_none_or_several_macs_presenting_the_key_leave_the_name_as_it_is(self):
        names = [("a.local", "22"), ("b.local", "22")]
        for presenting, said in [(set(), ""), ({"a.local", "b.local"}, "a.local, b.local all present its key")]:
            with self.subTest(presenting=presenting), patch.object(remote, "advertised", return_value=names), \
                    patch.object(remote, "presents", side_effect=lambda host, name, alias: name in presenting):
                self.assertIsNone(remote.rediscover("fake"))
                self.assertEqual(remote.RENAMED, {})
                self.assertIn(said, self.error.getvalue())
        # A name that is not multicast DNS is never searched for.
        self.settings["hostname"] = "mac.example.com"
        with patch.object(remote, "advertised") as browsed:
            self.assertIsNone(remote.rediscover("fake"))
        browsed.assert_not_called()

    def test_presents_asks_ssh_to_refuse_any_other_key_and_add_none(self):
        with patch.object(remote.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertTrue(remote.presents("fake", "mac-4.local", "mac-3.local"))
        command = run.call_args.args[0]
        for option in ["HostName=mac-4.local", "HostKeyAlias=mac-3.local", "StrictHostKeyChecking=yes",
                       "UpdateHostKeys=no", "CheckHostIP=no", f"ConnectTimeout={remote.REACH_TIMEOUT}"]:
            self.assertIn(option, command)
        # ssh takes the first value of an option, so the short timeout comes before SSH's own.
        self.assertLess(command.index(f"ConnectTimeout={remote.REACH_TIMEOUT}"),
                        command.index(f"ConnectTimeout={remote.CONNECT_TIMEOUT}"))
        self.assertEqual(command[-2:], ["fake", "true"])
        for outcome in [subprocess.CompletedProcess([], 255), subprocess.TimeoutExpired(["ssh"], 1), OSError("no")]:
            with self.subTest(outcome=outcome), patch.object(remote.subprocess, "run", side_effect=[outcome]):
                self.assertFalse(remote.presents("fake", "mac-4.local", "mac-3.local"))

    def test_the_check_before_a_dispatch_finds_a_renamed_farm_mac_and_only_on_a_failure_a_rename_explains(self):
        away = remote.Unreachable("fake cannot be reached: ssh: Could not resolve hostname mac-3.local", "wake it")
        other_key = remote.Misconfigured("ssh reached fake but could not log in: Host key verification failed.", "fix")
        refused = remote.Misconfigured("ssh reached fake but could not log in: Permission denied (publickey).", "fix")
        cases = [([away, None], "mac-4.local", None), ([other_key, None], "mac-4.local", None),
                 ([away], None, remote.Unreachable), ([other_key], None, remote.Misconfigured),
                 # A refused login and a working name are never taken for a rename.
                 ([refused], "unused", remote.Misconfigured), ([None], "unused", None)]
        for outcomes, found, kind in cases:
            with self.subTest(outcomes=outcomes, found=found), \
                    patch.object(remote, "check", side_effect=outcomes) as checked, \
                    patch.object(remote, "rediscover", return_value=found) as searched:
                if kind is None:
                    remote.reachable("fake")
                else:
                    with self.assertRaises(kind) as raised:
                        remote.reachable("fake")
                    self.assertIs(raised.exception, outcomes[0])
                self.assertEqual(checked.call_count, len(outcomes) if found != "unused" or kind is None else 1)
                self.assertEqual(searched.called, outcomes[0] in (away, other_key))

    def test_a_check_that_finds_no_rename_adds_nothing_to_the_verdict(self):
        """vocaro/queuekeeper#25: the search's empty result, "of the Macs offering ssh over Bonjour, other.local, none
        presents the key", was appended to the verdict, where it read as a diagnosis. The verdict is now ssh's alone."""
        away = remote.Unreachable("fake cannot be reached: ssh: Could not resolve hostname mac-3.local", "wake it")
        for names in ([("other.local", "22")], []):
            with self.subTest(names=names), patch.object(remote, "check", side_effect=[away]), \
                    patch.object(remote, "advertised", return_value=names) as browsed, \
                    patch.object(remote, "presents", return_value=False):
                with self.assertRaises(remote.Unreachable) as raised:
                    remote.reachable("fake")
                browsed.assert_called_once()
                self.assertIs(raised.exception, away)
                self.assertEqual(raised.exception.problem, away.problem)
                self.assertNotIn("Bonjour", self.error.getvalue())
                self.assertNotIn("presents", self.error.getvalue())

    def test_a_search_that_finds_macs_presenting_the_key_says_so_on_its_own_line(self):
        # The negative control: a search that finds a Mac presenting the key is reported, apart from the verdict.
        away = remote.Unreachable("fake cannot be reached: ssh: Could not resolve hostname mac-3.local", "wake it")
        names = [("a.local", "22"), ("b.local", "22")]
        with patch.object(remote, "check", side_effect=[away]), patch.object(remote, "advertised", return_value=names), \
                patch.object(remote, "presents", return_value=True):
            with self.assertRaises(remote.Unreachable) as raised:
                remote.reachable("fake")
        self.assertEqual(raised.exception.problem, away.problem)
        said = self.error.getvalue().splitlines()
        self.assertEqual(said, ["queuekeeper: mac-3.local does not reach fake, and a.local, b.local all present its key, "
                                "so queuekeeper chose none"])
        self.error.truncate(0)
        self.error.seek(0)
        with patch.object(remote, "check", side_effect=[away, None]), \
                patch.object(remote, "advertised", return_value=names[:1]), patch.object(remote, "presents", return_value=True):
            remote.reachable("fake")
        said = self.error.getvalue().splitlines()
        self.assertEqual(len(said), 1)
        self.assertTrue(said[0].startswith("queuekeeper: fake was renamed: mac-3.local no longer reaches it, and a.local"))

    def test_a_probe_that_fails_after_an_address_answered_searches_for_no_rename(self):
        """vocaro/queuekeeper#25: a probe that timed out once said "of the Macs offering ssh over Bonjour, none-6.local,
        none presents the key", which read as a diagnosis and said nothing of why it failed. A name an address of
        which answered on its ssh port reaches a Mac, which no rename explains."""
        answered = {"hostname": "mac-3.local", "port": 22, "addressFamily": "any",
                    "addresses": [{"address": "10.0.0.112", "seconds": 0.001, "outcome": "connected"}]}
        timed_out = subprocess.TimeoutExpired(["ssh"], remote.REACH_SECONDS)
        refused = subprocess.CompletedProcess([], 255, "", "Connection closed by 10.0.0.112 port 22\n")
        for outcome in (timed_out, refused):
            with self.subTest(outcome=outcome), patch.object(remote, "connection", return_value=answered), \
                    patch.object(remote, "ssh", side_effect=[outcome]), \
                    patch.object(remote, "local_network_lost", return_value=None), \
                    patch.object(remote, "advertised", return_value=[("none-6.local", "22")]) as browsed:
                with self.assertRaises(remote.Unreachable) as raised:
                    remote.reachable("fake")
                browsed.assert_not_called()
                self.assertNotIn("Bonjour", raised.exception.problem)
        # The negative controls: another key from an address that answered, and no address answering, are searched for.
        other_key = subprocess.CompletedProcess([], 255, "", "Host key verification failed.\n")
        silent = {**answered, "addresses": [{"address": "10.0.0.112", "seconds": 3.0, "outcome": "timed out"}]}
        for found, outcomes, kind in ((answered, [other_key], remote.Misconfigured), (silent, [], remote.Unreachable)):
            with self.subTest(kind=kind.__name__), patch.object(remote, "connection", return_value=found), \
                    patch.object(remote, "ssh", side_effect=outcomes), \
                    patch.object(remote, "local_network_lost", return_value=None), \
                    patch.object(remote, "advertised", return_value=[("none-6.local", "22")]) as browsed, \
                    patch.object(remote, "presents", return_value=False):
                with self.assertRaises(kind) as raised:
                    remote.reachable("fake")
                browsed.assert_called_once()
                self.assertNotIn("Bonjour", raised.exception.problem)

    def test_every_connection_finds_a_renamed_farm_mac_not_only_the_check_before_a_dispatch(self):
        # A foreground lane's preparing connection and `qk remote foreground` reach another Mac by ssh(),
        # which on 2026-11-03 said "wake worker" of a Mac renamed from -4 to -5.
        unresolved = subprocess.CompletedProcess([], 255, "", "ssh: Could not resolve hostname mac-3.local: "
                                                              "nodename nor servname provided, or not known\n")
        other_key = subprocess.CompletedProcess([], 255, "", "Host key verification failed.\n")
        answered = subprocess.CompletedProcess([], 0, '{"foreground": true}\n', "")
        for failure in [unresolved, other_key]:
            remote.RENAMED.clear()
            with self.subTest(failure=failure.stderr), \
                    patch.object(remote.subprocess, "run", side_effect=[failure, answered]) as run, \
                    patch.object(remote, "advertised", return_value=[("mac-4.local", "22")]), \
                    patch.object(remote, "presents", return_value=True):
                self.assertEqual(remote.ask("fake", {"foreground": True}), {"foreground": True})
                self.assertEqual(run.call_count, 2)
                self.assertIn("HostName=mac-4.local", run.call_args.args[0])
                self.assertNotIn("HostName=mac-4.local", run.call_args_list[0].args[0])
        self.assertIn("fake was renamed", self.error.getvalue())

    def test_a_connection_that_finds_no_rename_fails_at_once_with_ssh_s_own_words(self):
        unresolved = subprocess.CompletedProcess([], 255, "", "ssh: Could not resolve hostname mac-3.local: x\n")
        with patch.object(remote.subprocess, "run", side_effect=[unresolved]) as run, \
                patch.object(remote, "advertised", return_value=[("other.local", "22")]), \
                patch.object(remote, "presents", return_value=False):
            with self.assertRaises(remote.Misconfigured) as raised:
                remote.ask("fake", {"foreground": True})
        self.assertEqual(run.call_count, 1)
        self.assertNotIn("Bonjour", raised.exception.problem)
        self.assertNotIn("presents", raised.exception.problem)

    def test_a_connection_searches_only_on_failures_a_rename_explains(self):
        failures = [subprocess.CompletedProcess([], 255, "", "fake: Permission denied (publickey).\n"),
                    subprocess.CompletedProcess([], 255, "", "ssh: connect to host mac-3.local port 22: "
                                                             "Operation timed out\n"),
                    subprocess.CompletedProcess([], 1, "", "ssh: Could not resolve hostname mac-3.local: x\n"),
                    # Words not captured cannot be read.
                    subprocess.CompletedProcess([], 255, None, None)]
        for failure in failures:
            with self.subTest(failure=failure), patch.object(remote.subprocess, "run", side_effect=[failure]) as run, \
                    patch.object(remote, "rediscover") as searched:
                self.assertIs(remote.ssh("fake", "true", capture_output=True, text=True), failure)
            searched.assert_not_called()
            self.assertEqual(run.call_count, 1)
        # Another Mac already found renamed in this process is not searched for again.
        remote.RENAMED["fake"] = {"from": "mac-3.local", "to": "mac-4.local", "keyAlias": "mac-3.local"}
        unresolved = subprocess.CompletedProcess([], 255, "", "ssh: Could not resolve hostname mac-4.local: x\n")
        with patch.object(remote.subprocess, "run", side_effect=[unresolved]), \
                patch.object(remote, "rediscover") as searched:
            remote.ssh("fake", "true", capture_output=True, text=True)
        searched.assert_not_called()
        # Nor is one whose search finds nothing asked twice.
        remote.RENAMED.clear()
        with patch.object(remote.subprocess, "run", side_effect=[unresolved]) as run, \
                patch.object(remote, "rediscover", return_value=None) as searched:
            self.assertIs(remote.ssh("fake", "true", capture_output=True, text=True), unresolved)
        self.assertEqual((searched.call_count, run.call_count), (1, 1))

    def test_a_mac_that_gave_no_answer_costs_one_connect_timeout_in_a_command_that_asks_to_remember_it(self):
        """Doctor read each Mac of the farm several times, each a 10 s timeout on one that is away (vocaro/queuekeeper#207)."""
        timed_out = subprocess.CompletedProcess([], 255, "", "ssh: connect to host away port 22: Operation timed out\n")
        answered = subprocess.CompletedProcess([], 0, "ok\n", "")
        with patch.object(remote, "UNANSWERED", None):
            with patch.object(remote.subprocess, "run", side_effect=[timed_out, timed_out]) as run:
                for _ in range(2): remote.ssh("away", "true", capture_output=True, text=True)
            self.assertEqual(run.call_count, 2, "an ordinary process asks a Mac again each time")
            remote.remember_unanswered()
            with patch.object(remote.subprocess, "run", side_effect=[timed_out, answered]) as run:
                first = remote.ssh("away", "true", capture_output=True, text=True)
                again = remote.ssh("away", "true", capture_output=True, text=True)
                other = remote.ssh("other", "true", capture_output=True, text=True)
            self.assertIs(first, timed_out)
            self.assertEqual(run.call_count, 2, "away was not asked again, and another Mac still is")
            self.assertEqual(again.returncode, 255)
            self.assertIn("connect to host away port 22", again.stderr)
            self.assertIs(other, answered)
            # A refused login proves the Mac answered, so it is asked again.
            refused = subprocess.CompletedProcess([], 255, "", "fake: Permission denied (publickey).\n")
            with patch.object(remote.subprocess, "run", side_effect=[refused, answered]) as run:
                remote.ssh("near", "true", capture_output=True, text=True)
                self.assertIs(remote.ssh("near", "true", capture_output=True, text=True), answered)
            self.assertEqual(run.call_count, 2)


class SharedOriginTests(unittest.TestCase):
    """Placement preserves a usable shared origin across checkout slots (historical issue 78, #345)."""

    def test_a_local_url_is_told_from_a_network_one(self):
        for url in ["/Users/someone/Development/queuekeeper", "../example-project", "example-project",
                    "file:///Users/someone/Development/queuekeeper", "FILE:///tmp/kit", "./a:b"]:
            self.assertTrue(offload_host.local_url(url), url)
        for url in [remote.UPSTREAM, "http://example.com/kit.git", "ssh://git@github.com/vocaro/queuekeeper.git",
                    "git://example.com/kit.git", "git@github.com:vocaro/queuekeeper.git", "worker:kit.git"]:
            self.assertFalse(offload_host.local_url(url), url)

    def test_place_refuses_a_path_origin_and_leaves_the_shared_one(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = base / "source"
            subprocess.run(["git", "init", "-q", "-b", "main", str(source)], check=True)
            (source / "README.md").write_text("kit\n")
            commit = commit_all(source)
            repository = base / "example-project.git"
            subprocess.run(["git", "clone", "-q", "--bare", str(source), str(repository)], check=True)
            git(repository, "config", "remote.origin.url", remote.UPSTREAM)
            with self.assertRaises(offload_host.Refusal) as refused:
                offload_host.place(repository, base / "0/example-project", commit, "refs/heads/main",
                                   "/Users/someone/Development/queuekeeper")
            self.assertIn("a path on the sending Mac", str(refused.exception))
            self.assertIn(remote.UPSTREAM, refused.exception.fix)
            self.assertEqual(git(repository, "config", "--get", "remote.origin.url"), remote.UPSTREAM)
            self.assertFalse((base / "0").exists())
            # The positive control: a URL is written, and the commit placed.
            fork = "https://example.com/fork/example-project.git"
            offload_host.place(repository, base / "0/example-project", commit, "refs/heads/main", fork)
            self.assertEqual(git(repository, "config", "--get", "remote.origin.url"), fork)
            self.assertEqual(git(base / "0/example-project", "rev-parse", "HEAD"), commit)


    def test_concurrent_placements_set_the_same_shared_origin_once(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source, repository = base / "source", base / "example-project.git"
            subprocess.run(["git", "init", "-q", "-b", "main", str(source)], check=True)
            (source / "README.md").write_text("kit\n")
            commit = commit_all(source)
            subprocess.run(["git", "clone", "-q", "--bare", str(source), str(repository)], check=True)
            git(repository, "config", "--remove-section", "remote.origin")
            checkouts = [base / str(index) / "example-project" for index in range(2)]
            refs = [f"refs/dispatch/{index}" for index in range(2)]
            for ref in refs:
                git(repository, "update-ref", ref, commit)

            writing, second_reached = threading.Event(), threading.Event()
            config_lock = repository / "config.lock"
            real_git, real_flock = offload_host.git, fcntl.flock
            writes = []

            def run_git(*arguments, cwd=None):
                if arguments[2:4] != ("config", "remote.origin.url"):
                    return real_git(*arguments, cwd=cwd)
                writes.append(arguments[-1])
                if writing.is_set():
                    # Without the placement lock, the second writer meets Git's live config lock.
                    try:
                        return real_git(*arguments, cwd=cwd)
                    finally:
                        second_reached.set()
                config_lock.touch(exist_ok=False)
                writing.set()
                try:
                    self.assertTrue(second_reached.wait(stretched(30)))
                finally:
                    config_lock.unlink()
                return real_git(*arguments, cwd=cwd)

            def flock(descriptor, operation):
                if writing.is_set():
                    second_reached.set()
                return real_flock(descriptor, operation)

            with patch.object(offload_host, "git", run_git), patch.object(fcntl, "flock", flock), \
                    ThreadPoolExecutor(max_workers=2) as workers:
                first = workers.submit(offload_host.place, repository, checkouts[0], commit, refs[0], remote.UPSTREAM)
                self.assertTrue(writing.wait(stretched(30)))
                second = workers.submit(offload_host.place, repository, checkouts[1], commit, refs[1], remote.UPSTREAM)
                first.result(timeout=stretched(60))
                second.result(timeout=stretched(60))

            self.assertEqual(writes, [remote.UPSTREAM])
            self.assertEqual(git(repository, "config", "--get", "remote.origin.url"), remote.UPSTREAM)
            for checkout in checkouts:
                self.assertEqual(git(checkout, "rev-parse", "HEAD"), commit)


def toolkit_clone(base, home):
    """A bare origin under base holding one commit of main, a working clone of it to add commits from, and
    another Mac's own toolkit checkout under home, cloned from that origin at that commit."""
    origin, seed = base / "origin.git", base / "seed"
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    (seed / "README.md").write_text("kit\n")
    commit_all(seed)
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(origin)], check=True)
    git(seed, "remote", "add", "origin", str(origin))
    checkout = home / offload_host.TOOLKIT_CHECKOUT
    checkout.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(checkout)], check=True)
    return origin, seed, checkout


def land(seed, name="change.txt", text="change\n"):
    """A commit of main pushed to the seed's origin, as one landed on GitHub."""
    (seed / name).write_text(text)
    commit = commit_all(seed)
    git(seed, "push", "-q", "origin", "main")
    return commit


class ToolkitUpdateTests(unittest.TestCase):
    """offload_host.update_toolkit, which keeps another Mac's own toolkit checkout at origin/main when it can
    and leaves it otherwise, saying why, over a home that is a temporary directory."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name).resolve()
        self.home = self.base / "home"
        self.origin, self.seed, self.checkout = toolkit_clone(self.base, self.home)
        self.start = git(self.checkout, "rev-parse", "HEAD")

    def tearDown(self):
        self.temp.cleanup()

    def update(self, **request):
        # The update's 40 s deadline and its fetch's 25 s ran out under the gate's load on 2026-11-07, and ps had
        # what was left of them (#251); they stretch with load here, as the tests' other bounds do.
        with patch.object(offload_host, "UPDATE_FETCH_SECONDS", stretched(offload_host.UPDATE_FETCH_SECONDS)):
            return offload_host.update_toolkit({"path": offload_host.TOOLKIT_CHECKOUT, "root": remote.ROOT, **request},
                                               home=self.home, seconds=stretched(offload_host.UPDATE_SECONDS))

    def head(self):
        return git(self.checkout, "rev-parse", "HEAD")

    def test_configured_checkout_directory_is_used_for_policy_refresh(self):
        directory = self.home / "shared checkouts"
        directory.mkdir()
        moved = directory / "queuekeeper"
        self.checkout.rename(moved)
        with patch.dict(os.environ, {offload_host.CHECKOUTS_VARIABLE: str(directory)}):
            found = self.update()
        self.assertEqual(found["checkout"], str(moved))
        self.assertNotEqual(found["state"], "missing")

    def test_relative_checkout_directory_is_refused(self):
        with patch.dict(os.environ, {offload_host.CHECKOUTS_VARIABLE: "relative"}):
            with self.assertRaisesRegex(ValueError, "must be an absolute path"):
                offload_host.checkout_directory(self.home)

    def test_a_clean_checkout_on_main_behind_origin_is_fast_forwarded_and_then_current(self):
        land(self.seed, "one.txt")
        tip = land(self.seed, "two.txt")
        found = self.update()
        self.assertEqual((found["state"], found["head"], found["to"], found["behind"]), ("updated", self.start, tip, 2),
                         found)
        self.assertEqual(self.head(), tip)
        self.assertEqual(git(self.checkout, "status", "--porcelain"), "")
        self.assertEqual(self.update()["state"], "current")
        line, owner = remote.toolkit_line("fake", found)
        self.assertFalse(owner)
        self.assertEqual(line, f"updated fake's toolkit checkout ~/{offload_host.TOOLKIT_CHECKOUT} from {self.start[:12]} "
                               f"to {tip[:12]}, 2 commits of origin/main")
        self.assertEqual(remote.toolkit_line("fake", self.update()), (None, False))

    def test_a_commit_the_sender_names_that_the_checkout_holds_spares_the_fetch(self):
        git(self.checkout, "remote", "set-url", "origin", str(self.base / "nowhere.git"))
        found = self.update(want=self.start)
        self.assertEqual((found["state"], found["fetched"]), ("current", False), found)
        # The negative control: a commit it lacks fetches, and here the fetch fails.
        tip = land(self.seed)
        found = self.update(want=tip)
        self.assertEqual(found["state"], "failed", found)
        self.assertIn("fetching origin's main failed", found["reason"])
        self.assertEqual(self.head(), self.start)

    def test_changed_staged_or_untracked_paths_leave_it_as_it_is_and_ignored_ones_do_not(self):
        land(self.seed)
        (self.checkout / "README.md").write_text("the owner's edit\n")
        found = self.update()
        self.assertEqual(found["state"], "left", found)
        self.assertEqual(found["reason"], "it has 1 changed or untracked path: README.md")
        self.assertEqual((self.head(), (self.checkout / "README.md").read_text()), (self.start, "the owner's edit\n"))
        line, owner = remote.toolkit_line("fake", found)
        self.assertTrue(owner)
        self.assertIn(f"left fake's toolkit checkout ~/{offload_host.TOOLKIT_CHECKOUT} at {self.start[:12]} as it is: "
                      "it has 1 changed or untracked path: README.md", line)
        self.assertIn("the owner decides", line)
        git(self.checkout, "add", "README.md")
        self.assertEqual(self.update()["reason"], "it has 1 changed or untracked path: README.md")
        git(self.checkout, "reset", "-q", "--hard")
        (self.checkout / "notes.txt").write_text("the owner's notes\n")
        self.assertEqual(self.update()["reason"], "it has 1 changed or untracked path: notes.txt")
        self.assertEqual(self.head(), self.start)
        # The positive control: an ignored file stays, and the checkout moves.
        (self.checkout / ".git/info/exclude").write_text("notes.txt\n")
        self.assertEqual(self.update()["state"], "updated")
        self.assertEqual((self.checkout / "notes.txt").read_text(), "the owner's notes\n")

    def test_a_process_running_from_it_leaves_it_as_it_is_and_one_tied_only_to_its_root_does_not(self):
        land(self.seed)
        (self.checkout / "src").mkdir()
        nap = [sys.executable, "-c", "import time; time.sleep(300)"]
        def running(*arguments, cwd):
            child = subprocess.Popen([*nap, *arguments], cwd=cwd)
            self.addCleanup(child.wait)
            self.addCleanup(child.kill)
            return child
        working = running(cwd=self.checkout / "src")
        found = self.update()
        self.assertEqual(found["state"], "left", found)
        self.assertIn(f"a process runs from it: PID {working.pid}, working in ", found["reason"])
        working.kill()
        working.wait()
        naming = running(str(self.checkout / "README.md"), cwd=self.base)
        found = self.update()
        self.assertIn(f"PID {naming.pid}, naming {self.checkout / 'README.md'}", found.get("reason", ""), found)
        naming.kill()
        naming.wait()
        self.assertEqual(self.head(), self.start)
        # The positive control: a process at the checkout itself, naming only it, as a session names its project
        # root, runs nothing from its tree; nor does one in a worktree inside it.
        git(self.checkout, "worktree", "add", "-q", "--detach", str(self.checkout / ".claude/worktrees/session"))
        running(str(self.checkout), cwd=self.checkout)
        running(cwd=self.checkout / ".claude/worktrees/session")
        (self.checkout / ".git/info/exclude").write_text(".claude/\n")
        found = self.update()
        self.assertEqual(found["state"], "updated", found)

    def test_its_process_listing_keeps_a_floor_when_the_deadline_is_nearly_spent(self):
        # Under the gate's load the git steps used nearly all of the deadline, and ps given 1 s listed nothing (#221).
        floor = offload_host.UPDATE_LISTING_SECONDS
        self.assertEqual(offload_host.listing_budget(100.0, now=99.5), floor)
        self.assertEqual(offload_host.listing_budget(100.0, now=100.5), floor)
        self.assertEqual(offload_host.listing_budget(100.0, now=60.0), 40.0)  # control: more left than the floor

    def test_a_ps_that_did_not_finish_is_told_apart_from_one_that_listed_nothing(self):
        land(self.seed)
        asked = []
        def listed(output):
            def run(command, timeout=60):
                asked.append((command[0], timeout))
                return output if command[0] == "ps" else ""
            return run
        for output, reason in [(None, "ps did not finish within"), ("", "ps listed no processes, so what runs")]:
            asked.clear()
            with self.subTest(output=output):
                found = offload_host.update_toolkit({"path": offload_host.TOOLKIT_CHECKOUT, "root": remote.ROOT},
                                                    home=self.home, listed=listed(output),
                                                    seconds=stretched(offload_host.UPDATE_SECONDS))
                self.assertEqual(found["state"], "failed", found)
                self.assertTrue(found["reason"].startswith(reason), found)
                self.assertGreaterEqual(asked[0][1], offload_host.UPDATE_LISTING_SECONDS)
        self.assertEqual(self.head(), self.start)

    def test_another_branch_or_a_detached_head_leaves_it_as_it_is(self):
        land(self.seed)
        git(self.checkout, "checkout", "-q", "-b", "experiment")
        found = self.update()
        self.assertEqual((found["state"], found["reason"]), ("left", "it is on branch experiment, not main"), found)
        git(self.checkout, "checkout", "-q", "--detach", "main")
        found = self.update()
        self.assertEqual((found["state"], found["reason"]),
                         ("left", f"its HEAD is detached at {self.start[:12]}, not on main"), found)
        self.assertEqual(self.head(), self.start)
        self.assertEqual(git(self.checkout, "rev-parse", "experiment"), self.start)

    def test_a_checkout_at_a_release_tag_stays_there_and_says_nothing(self):
        """A Mac installed from a release keeps its tag until the owner checks out the next (vocaro/queuekeeper#351)."""
        git(self.checkout, "tag", "v1.0.0")
        git(self.checkout, "checkout", "-q", "--detach", "v1.0.0")
        land(self.seed)
        found = self.update()
        self.assertEqual((found["state"], found["tag"]), ("release", "v1.0.0"), found)
        self.assertEqual(self.head(), self.start)
        self.assertEqual(remote.toolkit_line("mini", found), (None, False))

    def test_commits_origin_lacks_leave_it_as_it_is_diverged_or_not(self):
        (self.checkout / "local.txt").write_text("local\n")
        local = commit_all(self.checkout)
        found = self.update()
        self.assertEqual((found["state"], found["reason"]), ("left", "it has 1 commit that origin/main lacks"), found)
        land(self.seed)
        found = self.update()
        self.assertEqual(found["state"], "left", found)
        self.assertEqual(found["reason"], "it has 1 commit that origin/main lacks and lacks 1 of origin/main's, so the "
                                          "two have diverged")
        self.assertEqual(self.head(), local)

    def test_an_origin_that_cannot_be_reached_leaves_it_as_it_is(self):
        land(self.seed)
        git(self.checkout, "remote", "set-url", "origin", str(self.base / "nowhere.git"))
        found = self.update()
        self.assertEqual(found["state"], "failed", found)
        self.assertIn("fetching origin's main failed, so it stays at", found["reason"])
        self.assertIn("`git fetch", found["reason"])
        self.assertEqual(self.head(), self.start)
        self.assertTrue(remote.toolkit_line("fake", found)[1])

    def test_a_force_pushed_main_is_fetched_and_followed_not_refused_silently(self):
        """A quiet fetch of a diverged remote-tracking ref exited 1 with no words (vocaro/queuekeeper#527)."""
        land(self.seed, "one.txt")
        self.assertEqual(self.update()["state"], "updated")
        git(self.seed, "reset", "-q", "--hard", "HEAD~1")
        (self.seed / "other.txt").write_text("other\n")
        tip = commit_all(self.seed)
        git(self.seed, "push", "-q", "--force", "origin", "main")
        found = self.update()
        self.assertNotEqual(found["state"], "failed", found)
        self.assertEqual(found.get("upstream"), tip, found)

    def test_a_fetch_that_exits_1_without_a_word_says_so_and_names_the_revision_it_stays_at(self):
        land(self.seed)
        real = subprocess.Popen

        def popen(command, *args, **keywords):
            if "fetch" in command:
                return real(["sh", "-c", "exit 1"], *args, **keywords)
            return real(command, *args, **keywords)

        with patch.object(offload_host.subprocess, "Popen", popen):
            found = self.update()
        self.assertEqual(found["state"], "failed", found)
        self.assertIn(f"stays at {self.start[:12]}", found["reason"])
        self.assertIn("exited 1: no output", found["reason"])
        self.assertEqual(self.head(), self.start)

    def test_a_fetch_that_hangs_ends_at_the_deadline_with_what_it_started(self):
        land(self.seed)
        hang = self.base / "hang"
        marker = self.base / "hang.pid"
        hang.write_text(f"#!/bin/sh\necho $$ > {shlex.quote(str(marker))}\nexec sleep 300\n")
        host_isolation.executable(hang)
        git(self.checkout, "remote", "set-url", "origin", "ssh://example.invalid/kit.git")
        # The deadline is the behavior under test, and each is held to it, its ceiling stretching with load. Under
        # load the update's earlier git steps and git's own start can use all of 2 s before the fetch starts the
        # stand-in, which then has nothing to show stopped (vocaro/queuekeeper#182); so a deadline that ended
        # before it started is tried again, doubled.
        for seconds in (2, 4, 8, 16):
            marker.unlink(missing_ok=True)
            began = time.monotonic()
            with patch.dict(os.environ, {"GIT_SSH_COMMAND": str(hang)}):
                found = offload_host.update_toolkit({"path": offload_host.TOOLKIT_CHECKOUT}, home=self.home,
                                                    seconds=seconds)
            self.assertLess(time.monotonic() - began, seconds + stretched(13))
            self.assertEqual(found["state"], "failed", found)
            self.assertEqual(self.head(), self.start)
            # Its pid, once written whole: a stand-in stopped between making the file and writing it shows nothing.
            written = marker.read_text().strip() if marker.exists() else ""
            if written: break
        self.assertTrue(written, f"the fetch never started its ssh in {seconds} s: {found}")
        self.assertIn("`git fetch` did not finish in", found["reason"])
        # What git started for the fetch was stopped with it.
        pid = int(written)
        deadline = time.monotonic() + stretched(5)
        while time.monotonic() < deadline:
            try: os.kill(pid, 0)
            except ProcessLookupError: break
            time.sleep(0.05)
        with self.assertRaises(ProcessLookupError): os.kill(pid, 0)

    def test_a_missing_checkout_and_a_held_lock_are_said_and_change_nothing(self):
        shutil.rmtree(self.checkout)
        found = self.update()
        self.assertEqual((found["state"], found["reason"]),
                         ("missing", f"there is no git checkout at ~/{offload_host.TOOLKIT_CHECKOUT}"), found)
        self.assertTrue(remote.toolkit_line("fake", found)[1])
        # A folder left with no .git, as moved evidence leaves one, says how to make it a checkout (#461).
        self.checkout.mkdir()
        (self.checkout / "evidence.txt").write_text("keep")
        found = self.update()
        self.assertEqual(found["state"], "missing", found)
        self.assertIn("exists but holds no .git", found["reason"])
        self.assertIn("git init -b main", found["reason"])
        self.assertEqual([path.name for path in self.checkout.iterdir()], ["evidence.txt"])
        shutil.rmtree(self.checkout)
        self.origin, self.seed, self.checkout = toolkit_clone(self.base / "again", self.home)
        land(self.seed)
        lock = self.home / remote.ROOT / offload_host.UPDATE_LOCK
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            found = self.update()
        self.assertEqual(found["state"], "busy", found)
        self.assertEqual(remote.toolkit_line("fake", found), (None, False))
        self.assertEqual(self.update()["state"], "updated")

    def test_an_update_that_raises_still_lets_the_census_answer(self):
        with patch.object(offload_host, "update_toolkit", side_effect=RuntimeError("broken")), \
                patch.object(offload_host, "leftovers", return_value={"leftovers": [], "unchecked": []}):
            found = offload_host.answer({"leftovers": remote.ROOT, "toolkitCheckout": {"path": "x"}})
        self.assertEqual(found["leftovers"], [])
        self.assertEqual(found["toolkitCheckout"], {"state": "failed", "path": "x", "reason": "RuntimeError: broken"})

    def test_the_request_names_this_macs_origin_main_unless_told_to_fetch(self):
        request = remote.update_request()
        self.assertEqual((request["path"], request["root"]), (offload_host.TOOLKIT_CHECKOUT, remote.ROOT))
        expected = subprocess.run(["git", "-C", str(config.TOOLKIT_ROOT), "rev-parse", "--verify", "--quiet",
                                   "refs/remotes/origin/main^{commit}"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(request.get("want"), expected or None)
        self.assertNotIn("want", remote.update_request(want=False))


class GateHostPoolTests(unittest.TestCase):
    def test_the_macs_work_is_offered_to_are_the_farm_s_that_take_work_now(self):
        with farm_fixture.only():
            self.assertEqual((remote.configured(), farm.destinations()), (None, ()))
        with farm_fixture.only("studio"):
            self.assertEqual((remote.configured(), farm.destinations()), ("studio", ("studio",)))
        with farm_fixture.only("studio", farm_fixture.mac("mini", state="paused"), "rented"):
            self.assertEqual((remote.configured(), farm.destinations()), ("studio", ("studio", "rented")))
        # A paused first Mac leaves the next the one a plain offer goes to.
        with farm_fixture.only(farm_fixture.mac("studio", state="paused"), "mini"):
            self.assertEqual((remote.configured(), farm.destinations()), ("mini", ("mini",)))

    def test_a_mac_has_room_in_a_slot_beyond_the_guaranteed_ones_when_its_admission_would_open_one(self):
        # On every Mac, whatever the farm holds (vocaro/queuekeeper#211): until then only on another Mac of several.
        capacity = {"slots": 1, "slotsMax": 2, "busy": [0], "cpuBusy": 10, "busyLimit": 70,
                    "sinceAdmission": 15, "settle": 5, "memory": 1}
        for mac in ("gate-03", "this Mac"):
            self.assertIsNone(remote.spare(capacity, mac))
            self.assertIn("whole-host lane", remote.spare(capacity, mac, whole_host=True))
        refused = {"every guaranteed slot of gate-03 is busy (HEAVY_SLOTS=1)": {"busy": [0, 1]},
                   "gate-03 is busy (CPU 80% busy, at or above its HEAVY_BUSY_LIMIT=70%) and admitted work runs there, "
                   "so it takes no more": {"cpuBusy": 80},
                   "every guaranteed slot of gate-03 is busy (HEAVY_SLOTS=1), and the CPU busy share of gate-03, which "
                   "HEAVY_BUSY_LIMIT=70% (gate-03's limit) bounds, is unavailable": {"cpuBusy": None},
                   "every guaranteed slot of gate-03 is busy (HEAVY_SLOTS=1), and the CPU of gate-03 does not yet show "
                   "the job admitted 2s ago, within HEAVY_SETTLE_SECONDS=5": {"sinceAdmission": 2},
                   "every guaranteed slot of gate-03 is busy (HEAVY_SLOTS=1), and on gate-03 memory pressure is level 2 "
                   "(warning), not 1 (normal)": {"memory": 2}}
        for expected, changed in refused.items():
            with self.subTest(changed=changed):
                self.assertEqual(remote.spare({**capacity, **changed}, "gate-03"), expected)

    def test_headroom_is_a_macs_limit_less_its_busy_share_and_the_most_comes_first(self):
        self.assertEqual(remote.headroom({"cpuBusy": 40.0, "busyLimit": 90.0}), 50.0)
        self.assertEqual(remote.headroom({"cpuBusy": 40.0, "busyLimit": 70}), 30.0)
        self.assertEqual(remote.headroom({"cpuBusy": 93.4, "busyLimit": 90.0}), -3.4)
        for unread in ({"busyLimit": 90.0}, {"cpuBusy": None, "busyLimit": 90.0}, {"cpuBusy": True, "busyLimit": 90.0},
                       {"cpuBusy": 10.0}):
            self.assertIsNone(remote.headroom(unread))
        # The most first; equals in the farm's order, this Mac after the Macs the farm lists; an unread CPU last.
        candidates = [(30.0, 0, "studio", "studio"), (None, 1, "mini", "mini"), (50.0, 2, "rented", "rented"),
                      (-5.0, 3, "old", "old"), (50.0, 4, None, "this Mac")]
        ordered = sorted(candidates, key=remote.most_headroom)
        self.assertEqual([name for *_rest, name in ordered], ["rented", "this Mac", "studio", "old", "mini"])
        self.assertEqual(remote.headroom_words(ordered),
                         "rented has the most headroom of the Macs with spare capacity, 50 points under its CPU limit: "
                         "this Mac 50 points under its CPU limit, studio 30 points under its CPU limit, old 5 points "
                         "over its CPU limit, mini its CPU unread")

    def test_a_later_mac_takes_the_gate_and_preparation_stays_with_its_mac(self):
        attempts = []

        def send(host, sent):
            attempts.append((host, dict(sent)))
            sent["prepared"] = host
            if host == "gate-03": raise remote.Busy("another gate took the slot")
            return 5  # a real failing verdict must stop placement

        offer = remote.Offer("gate", "run here", send, whole_host=True, queue_gate=True,
                             hosts=("worker", "gate-03", "gate-04", "unused"))
        free = {"slots": 1, "slotsMax": 1, "busy": [], "busyLimit": 70}
        busy = {**free, "wholeHost": ["another gate"]}
        with patch.object(remote, "reachable") as reachable, \
                patch.object(remote, "capacity_there", side_effect=[busy, free, busy, busy, busy, free, free, busy]), \
                patch.object(remote.offload_host, "capacity", return_value=free), \
                contextlib.redirect_stderr(StringIO()):
            # Every Mac is read before one is chosen. No reading gives a busy share, so the farm's order decides
            # among the Macs with room, and this Mac, which has room too, comes after the Macs the farm lists.
            self.assertEqual(offer.make(), "worker is running a whole-host lane: another gate; "
                             "gate-04 is running a whole-host lane: another gate; "
                             "unused is running a whole-host lane: another gate; another gate took the slot")
            self.assertEqual(offer.again(), 5)
        self.assertEqual(attempts, [("gate-03", {}), ("gate-03", {"prepared": "gate-03"}), ("gate-04", {})])
        self.assertEqual(reachable.call_count, 8)

    def test_an_offer_scoped_to_the_third_mac_keeps_that_scope_when_retried(self):
        # This Mac and occupied run the paired checks. The candidate's scope omits both, even if the farm
        # subsequently lists another Mac. A declined or unreachable spare gives no permission to widen it.
        away = remote.Unreachable("spare could not be reached", "wake it")
        with farm_fixture.only("occupied", "spare", "newly-added"), \
                patch.object(remote.farm, "destinations") as destinations, \
                patch.object(remote, "reachable", side_effect=[None, away, None]) as reachable, \
                patch.object(remote.offload_host, "capacity") as local_capacity, \
                patch.object(remote, "execute", side_effect=[remote.Busy("its slots are busy"), 0]) as execute, \
                contextlib.redirect_stderr(StringIO()):
            offer = remote.first(".", {}, "gate", [], None, fallback=False, queue_gate=True, hosts=("spare",))
            self.assertEqual(offer.status, resources.BUSY)
            self.assertIsNone(offer.again())
            self.assertEqual(offer.again(), 0)

        destinations.assert_not_called()
        local_capacity.assert_not_called()
        self.assertEqual([call.args[0] for call in reachable.call_args_list], ["spare"] * 3)
        self.assertEqual([call.args[2] for call in execute.call_args_list], ["spare"] * 2)

    def test_a_lost_dispatch_or_bad_configuration_never_starts_another_copy(self):
        free = {"slots": 1, "slotsMax": 1, "busy": [], "busyLimit": 70}
        for error in (remote.Lost("run may still be alive"), remote.Misconfigured("bad Xcode", "match Xcode")):
            with self.subTest(error=type(error).__name__), patch.object(remote, "reachable") as reachable, \
                    patch.object(remote, "capacity_there", return_value=free), \
                    patch.object(remote.offload_host, "capacity", return_value=free), \
                    patch.object(remote, "execute", side_effect=error), \
                    farm_fixture.only("gate-03", "gate-04"), contextlib.redirect_stderr(StringIO()):
                if isinstance(error, remote.Lost):
                    with self.assertRaises(remote.Lost):
                        remote.first(".", {}, "gate", [], None, queue_gate=True, exclude="gate-03")
                else:
                    offer = remote.first(".", {}, "gate", [], None, queue_gate=True, exclude="gate-03")
                    self.assertEqual(offer.status, remote.MISCONFIGURED)
                reachable.assert_called_once_with("gate-04")

    def test_an_offload_only_gate_stays_off_both_the_workstation_and_the_excluded_mac(self):
        with farm_fixture.only("occupied", "spare"), patch.object(remote, "reachable") as reachable, \
                patch.object(remote.offload_host, "capacity") as here, \
                patch.object(remote, "execute", side_effect=remote.Busy("the spare Mac did not admit it")) as execute, \
                contextlib.redirect_stderr(StringIO()):
            offer = remote.first(".", {}, "gate", [], None, fallback=False, queue_gate=True, exclude="occupied")
            self.assertEqual(offer.status, resources.BUSY)
        here.assert_not_called()
        reachable.assert_called_once_with("spare")
        self.assertEqual(execute.call_args.args[2], "spare")


class MacSettingsPlacementTests(unittest.TestCase):
    """A Mac's own settings say which kinds of work it takes and which labels it has, and a lane says which labels it
    needs (the owner's decision, 2026-11-17, vocaro/queuekeeper#211): placement passes over a Mac that does not take
    the work, this Mac as any other, and never waits for it."""

    FREE = {"slots": 3, "slotsMax": 6, "busy": [], "busyLimit": 75}
    FILE = "/Users/builder/Library/Application Support/queuekeeper/mac-settings.json"

    def reading(self, labels=(), **takes):
        return {**self.FREE, "takes": {"wholeHost": True, "exclusive": True, "model": True, "foreground": False, **takes},
                "takesSet": sorted(takes), "labels": sorted(labels), "settingsFile": self.FILE}

    def offer(self, taken, **need):
        def send(host, sent):
            taken.append(host)
            return 0
        return remote.Offer("gate", "`qk run --here gate`", send, **need)

    def test_a_mac_declines_the_kinds_of_work_its_settings_say_it_takes_none_of(self):
        whence = f", by its settings ({self.FILE})"
        cases = [({"whole_host": True}, "wholeHost", f"studio takes no whole-host gates{whence}"),
                 ({"exclusive": True}, "exclusive", f"studio takes no exclusive work{whence}"),
                 ({"model": True}, "model", f"studio takes no model runs{whence}"),
                 ({"foreground": True}, "foreground", f"studio takes no foreground work{whence}")]
        for need, kind, expected in cases:
            with self.subTest(kind=kind):
                declined = remote.unfit(self.reading(**{kind: False}), "studio", **need)
                self.assertEqual(declined, expected)
                self.assertIsInstance(declined, remote.Unfit)
                # The test of room says the same, before anything else it reads, and takes the work it does take.
                room = {key: value for key, value in need.items() if key != "foreground"}
                if room:
                    self.assertEqual(remote.spare({**self.reading(**{kind: False}), "busy": [0, 1, 2]}, "studio", **room),
                                     expected)
                self.assertIsNone(remote.unfit(self.reading(**{kind: True}), "studio", **need))
                # Work of another kind is none of that setting's.
                self.assertIsNone(remote.unfit(self.reading(**{kind: False}), "studio"))
        # Exclusive work is no whole-host gate, though it takes the whole host.
        self.assertIsNone(remote.unfit(self.reading(wholeHost=False), "studio", whole_host=True, exclusive=True))
        # A reading that says nothing of what its Mac takes, as an older toolkit's, declines nothing.
        for older in (self.FREE, {**self.FREE, "takes": None, "labels": None}, {**self.FREE, "takes": {"wholeHost": None}}):
            self.assertIsNone(remote.unfit(older, "studio", whole_host=True, model=True, foreground=True))
            self.assertIsNone(remote.spare(older, "studio", whole_host=True, model=True))

    def test_a_mac_takes_a_lane_only_with_every_label_the_lane_needs(self):
        has = self.reading(labels=["apple-m5-max", "unity-license"])
        self.assertIsNone(remote.unfit(has, "studio", labels=("unity-license",)))
        self.assertIsNone(remote.unfit(has, "studio", labels=("unity-license", "apple-m5-max")))
        self.assertEqual(remote.unfit(has, "studio", labels=("unity-license", "ios-device")),
                         "studio lacks the label ios-device that the work needs (its labels: apple-m5-max, unity-license, "
                         f"by its settings ({self.FILE}))")
        self.assertEqual(remote.spare(self.reading(), "this Mac", labels=("a", "b")),
                         f"this Mac lacks the labels a, b that the work needs (its labels: none, by its settings ({self.FILE}))")
        # An older toolkit's reading has no labels, so it has none a lane needs.
        self.assertEqual(remote.unfit(self.FREE, "studio", labels=("a",)),
                         "studio lacks the label a that the work needs (its labels: none, by its settings)")

    def test_what_a_lane_needs_is_its_kind_and_the_labels_of_its_group(self):
        lanes = {"suite": {"command": ["x"], "labels": ["gpu"]}, "model": {"command": ["x"], "model": True},
                 "screen": {"command": ["x"], "foreground": True, "labels": ["gpu", "display"]},
                 "all": {"parallel": ["suite", "screen"], "labels": ["license"]}}
        self.assertEqual(remote.lane_needs(lanes, "suite"), {"model": False, "labels": ("gpu",), "foreground": False, "width": 0})
        self.assertEqual(remote.lane_needs(lanes, "model"), {"model": True, "labels": (), "foreground": False, "width": 0})
        self.assertEqual(remote.lane_needs(lanes, "screen"), {"model": False, "labels": ("gpu", "display"), "foreground": True, "width": 0})
        self.assertEqual(remote.lane_needs({"wide": {"command": ["x"], "width": 3}}, "wide")["width"], 3)
        self.assertEqual(remote.lane_needs(lanes, "all")["labels"], ("license", "gpu", "display"))

    def test_a_mac_that_declines_the_work_is_passed_over_and_holds_no_place_for_it(self):
        readings = {"mini": self.reading(wholeHost=False), "studio": self.reading()}
        taken, here = [], {**self.reading(), "busy": [0]}
        with farm_fixture.only("mini", "studio"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", side_effect=lambda host, **options: readings[host]), \
                patch.object(remote.offload_host, "capacity", return_value=here), \
                patch("sys.stderr", new_callable=StringIO):
            offered = self.offer(taken, whole_host=True)
            self.assertEqual(offered.make(), 0)
            self.assertEqual((taken, offered.host), (["studio"], "studio"))
            self.assertEqual(list(offered.unfit), ["mini"])
            # Busy, the Mac that takes it is waited for, and the one that declines it never is: not offered the
            # lane when no Mac has room, and given no place in its queue.
            readings["studio"] = {**self.reading(), "busy": [1]}
            waiting = self.offer(taken, whole_host=True)
            self.assertEqual(waiting.make(), 0)
            self.assertEqual(taken, ["studio", "studio"])
            waiting.place, waiting.label = resources.Place(), "Example gate"
            self.assertEqual(remote.places_for(waiting, False).hosts, ("studio",))
            # Ordinary work is none of that setting's, and goes to the Mac first in the farm's order.
            ordinary = self.offer(taken)
            self.assertEqual(ordinary.make(), 0)
            self.assertEqual((taken[-1], ordinary.unfit), ("mini", {}))

    def test_this_mac_is_judged_by_its_settings_as_every_other_is(self):
        there, here, taken = self.reading(wholeHost=False), self.reading(), []
        with farm_fixture.only("mini"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", return_value=there), \
                patch.object(remote.offload_host, "capacity", side_effect=lambda **options: here), \
                patch("sys.stderr", new_callable=StringIO) as said:
            # The farm's Mac declines the lane and this Mac takes it: it goes to this Mac's queue, with room or not.
            offered = self.offer(taken, whole_host=True)
            self.assertEqual(offered.make(), f"mini takes no whole-host gates, by its settings ({self.FILE})")
            here = {**self.reading(), "busy": [0]}
            offered = self.offer(taken, whole_host=True)
            self.assertEqual(offered.make(),
                             f"mini takes no whole-host gates, by its settings ({self.FILE}); a whole-host lane needs "
                             "every guaranteed slot of this Mac (HEAVY_SLOTS=3) free, and 1 is busy")
            self.assertIsNotNone(offered.busy)
            self.assertEqual(taken, [])
            # No Mac takes it: nothing runs anywhere, and it stops for whoever sets what the Macs take.
            here = self.reading(wholeHost=False)
            offered = self.offer(taken, whole_host=True)
            self.assertEqual(offered.make(), remote.MISCONFIGURED)
            self.assertIsNone(offered.busy)
        self.assertEqual(taken, [])
        self.assertIn(f"queuekeeper: gate not run: no Mac takes gate: mini takes no whole-host gates, by its settings "
                      f"({self.FILE}); this Mac takes no whole-host gates, by its settings ({self.FILE})", said.getvalue())
        self.assertIn("queuekeeper: to fix it, have a Mac take it, in its mac-settings.json", said.getvalue())

    def test_work_that_never_runs_here_stops_when_no_other_mac_takes_it(self):
        with farm_fixture.only("mini"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", return_value=self.reading(labels=["a"])), \
                patch.object(remote.offload_host, "capacity", return_value=self.reading(labels=["b"])), \
                patch("sys.stderr", new_callable=StringIO):
            taken = []
            offered = self.offer(taken, labels=("b",), hosts=("mini", "studio"))
            self.assertEqual(offered.make(fallback=False), remote.MISCONFIGURED)
            self.assertEqual(taken, [])

    def test_a_lane_that_waits_on_one_mac_waits_only_on_one_that_takes_it(self):
        readings = {"mini": {**self.reading(model=False), "busy": [0]}, "studio": {**self.reading(), "busy": [0, 1, 2]},
                    "rented": self.reading(labels=["gpu"])}
        with patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", side_effect=lambda host, **options: readings[host]):
            lane = {"command": ["x"], "model": True}
            # The first with room, else the first that takes it, and never one that declines it.
            self.assertEqual(remote.waiting_host(("mini", "studio", "rented"), lane), "rented")
            self.assertEqual(remote.waiting_host(("mini", "studio"), lane), "studio")
            with self.assertRaisesRegex(remote.Declined, "no Mac takes it: mini takes no model runs, by its settings"):
                remote.waiting_host(("mini",), lane)
            self.assertEqual(remote.waiting_host(("mini", "rented"), {"command": ["x"]}, ("gpu",)), "rented")
            with self.assertRaisesRegex(remote.Declined, "no Mac takes it: mini lacks the label gpu .*; studio lacks the label gpu"):
                remote.waiting_host(("mini", "studio"), {"command": ["x"]}, ("gpu",))
        # One Mac, and a lane that needs nothing of it: it is the one, unread, as before.
        with patch.object(remote, "reachable") as reached, patch.object(remote, "capacity_there") as read:
            self.assertEqual(remote.waiting_host(("mini",), {"command": ["x"]}), "mini")
            self.assertEqual(remote.waiting_host(("mini",)), "mini")
            reached.assert_not_called()
            read.assert_not_called()

    def test_foreground_work_goes_only_to_the_macs_whose_own_settings_take_it(self):
        """The foreground mark alone, on any Mac: until vocaro/queuekeeper#211 the farm's own file marked a Mac, and
        while it marked none its first Mac took foreground work."""
        said = lambda value: self.reading(foreground=value)
        unsaid = self.reading()
        marked = {**farm_fixture.mac("studio"), "foreground": True}
        cases = [
            # No Mac's settings say so: none takes it, the farm's first no more than one an earlier toolkit marked.
            ((farm_fixture.mac("mini"), farm_fixture.mac("studio")), {"mini": unsaid, "studio": unsaid}, ()),
            ((farm_fixture.mac("mini"), marked), {"mini": unsaid, "studio": unsaid}, ()),
            # A Mac's own word is the whole of it, in the farm's order.
            ((farm_fixture.mac("mini"), marked), {"mini": said(True), "studio": said(False)}, ("mini",)),
            ((farm_fixture.mac("mini"), farm_fixture.mac("studio")), {"mini": said(True), "studio": said(True)},
             ("mini", "studio")),
            # A reading that says nothing of what its Mac takes, as an older toolkit's, is no word that it does.
            ((farm_fixture.mac("mini"),), {"mini": self.FREE}, ()),
        ]
        for macs, readings, expected in cases:
            with self.subTest(expected=expected), farm_fixture.only(*macs), patch.object(remote, "reachable"), \
                    patch.object(remote, "capacity_there", side_effect=lambda host, **options: readings[host]):
                self.assertEqual(remote.foreground_hosts(), expected)
        # A companion already gates on the only foreground Mac; a paired lane cannot be sent to it.
        with farm_fixture.only("mini"), patch.object(remote, "reachable") as reached:
            self.assertEqual(remote.foreground_lane(".", {}, "screen", [], None, exclude="mini"), resources.BUSY)
            reached.assert_not_called()
        # A Mac that cannot be reached now is none, since a lane could not be sent to it either; the lane then says
        # why that Mac could not be asked, and what a session can do meanwhile, not that no Mac is marked.
        gone = remote.Unreachable("mini cannot be reached: Host is down", "wake mini")
        with farm_fixture.only("mini"), patch.object(remote, "reachable", side_effect=gone):
            away = []
            self.assertEqual((remote.foreground_hosts(away), away), ((), [gone]))
            with self.assertRaisesRegex(remote.Unreachable, "Host is down; to fix it, wake mini; or ask the owner for a "
                                                            "window on this Mac's foreground"):
                remote.foreground_lane(".", {}, "screen", [], None)
        with farm_fixture.only("mini"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", return_value=unsaid), \
                self.assertRaisesRegex(ValueError, "screen takes a Mac's screen, and no Mac of the farm takes foreground "
                                                   "work, by its own settings \\(mac-settings.json\\): mark one with "
                                                   "`qk farm foreground NAME`"):
            remote.foreground_lane(".", {}, "screen", [], None)
        # A foreground lane a Mac offers on goes only to Macs that take foreground work, as any kind does.
        self.assertEqual(remote.unfit(unsaid, "studio", foreground=True),
                         f"studio takes no foreground work, by its settings ({self.FILE})")
        self.assertIsNone(remote.unfit(said(True), "studio", foreground=True))


class FanOutTests(unittest.TestCase):
    """Any work, not a queue gate alone, is offered to each of the farm's Macs in order (Offer.attempt)."""

    FREE = {"slots": 3, "slotsMax": 6, "busy": [], "busyLimit": 75}

    def offer(self, taken, **need):
        def send(host, sent):
            taken.append(host)
            return 0
        return remote.Offer("gate", "`qk run --here gate`", send, **need)

    def test_a_whole_host_lane_goes_at_once_to_an_idle_third_mac_behind_a_lightly_loaded_second(self):
        """This Mac full, the second with one slot busy, which a whole-host lane needs free, the third idle: the
        lane starts on the third and waits for neither of the others."""
        readings = {"mini": {**self.FREE, "busy": [0]}, "studio": self.FREE}
        taken, here = [], {**self.FREE, "busy": [0, 1, 2]}
        with farm_fixture.only("mini", "studio"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", side_effect=lambda host, **options: readings[host]), \
                patch.object(remote.offload_host, "capacity", return_value=here) as local, \
                contextlib.redirect_stderr(StringIO()):
            offered = self.offer(taken, whole_host=True)
            self.assertEqual(offered.make(), 0)
            # The negative control: ordinary work, which a free guaranteed slot serves, goes to another Mac.
            self.assertEqual(self.offer(taken).make(), 0)
        self.assertEqual((taken, offered.host), (["studio", "mini"], "studio"))
        # This Mac is a candidate as each of them is, so it was read for each offer, and had no room.
        self.assertEqual(local.call_count, 2)

    def test_a_mac_that_declines_or_is_away_is_passed_over_for_the_next(self):
        away = remote.Unreachable("mini cannot be reached", "wake it")
        taken = []

        def send(host, sent):
            if host == "studio": raise remote.Busy("every checkout is in use")
            taken.append(host)
            return 0
        with farm_fixture.only("mini", "studio", "rented"), \
                patch.object(remote, "reachable", side_effect=lambda host: (_ for _ in ()).throw(away) if host == "mini" else None), \
                patch.object(remote, "capacity_there", return_value=self.FREE), \
                patch.object(remote.offload_host, "capacity", return_value=self.FREE), contextlib.redirect_stderr(StringIO()):
            offered = remote.Offer("the command", "`qk admit --here`", send)
            self.assertEqual(offered.make(), 0)
        self.assertEqual((taken, offered.host), (["rented"], "rented"))

    def test_with_no_spare_capacity_anywhere_the_first_mac_reached_is_asked_first_and_named(self):
        full, taken = {**self.FREE, "busy": [0, 1, 2, 3, 4, 5]}, []
        with farm_fixture.only(farm_fixture.mac("mini.local", "mini"), "studio"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", return_value=full), \
                patch.object(remote.offload_host, "capacity", return_value=full), \
                patch("sys.stderr", new_callable=StringIO) as error:
            self.assertEqual(self.offer(taken).make(), 0)
            said = error.getvalue()
            # While this Mac has spare capacity, nothing is offered and the work goes to this Mac's queue.
            with patch.object(remote.offload_host, "capacity", return_value=self.FREE):
                offered = self.offer(taken)
                offered.make()
        self.assertEqual(taken, ["mini.local"])
        self.assertIn("no Mac has spare capacity for gate now (every guaranteed slot of mini is busy", said)
        self.assertIn("mini asked first", said)
        self.assertEqual(offered.status, "every guaranteed slot of mini is busy (HEAVY_SLOTS=3); "
                                         "every guaranteed slot of studio is busy (HEAVY_SLOTS=3)")
        self.assertEqual(offered.busy, offered.status)

    def test_this_mac_is_judged_for_room_as_every_other_mac_is(self):
        """One test of room (vocaro/queuekeeper#211, steps 2 and 3). A slot beyond the guaranteed ones, where
        admission would take one, counts as room; it counted on the others of a farm of several and never on this
        Mac, which was read as full and the work offered to a Mac with nothing free."""
        beyond = {**self.FREE, "busy": [0, 1, 2], "cpuBusy": 10.0, "sinceAdmission": 60.0, "settle": 30.0, "memory": 1}
        full = {**self.FREE, "busy": [0, 1, 2, 3, 4, 5]}
        taken = []
        with farm_fixture.only("mini", "studio"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", return_value=full), \
                patch.object(remote.offload_host, "capacity", return_value=beyond), \
                patch("sys.stderr", new_callable=StringIO) as error:
            offered = self.offer(taken)
            offered.make()
        # This Mac has room, so the work goes to its queue and nothing is offered.
        self.assertEqual(taken, [])
        self.assertEqual(offered.busy, "every guaranteed slot of mini is busy (HEAVY_SLOTS=3); "
                                       "every guaranteed slot of studio is busy (HEAVY_SLOTS=3)")
        self.assertIn("trying gate on this Mac", error.getvalue())
        # The same reading is room on another Mac of the same farm, as it was.
        with farm_fixture.only("mini", "studio"), patch.object(remote, "reachable"), \
                patch.object(remote, "capacity_there", side_effect=lambda host, **options: beyond if host == "studio" else full), \
                patch.object(remote.offload_host, "capacity", return_value=full), contextlib.redirect_stderr(StringIO()):
            self.assertEqual(self.offer(taken).make(), 0)
        self.assertEqual(taken, ["studio"])
        # Whatever withholds that slot from admission withholds it here too, on this Mac as on another.
        for changed in ({"cpuBusy": 80.0}, {"sinceAdmission": 2.0}, {"memory": 2}, {"busy": [0, 1, 2, 3, 4, 5]}):
            with self.subTest(changed=changed), farm_fixture.only("mini", "studio"), patch.object(remote, "reachable"), \
                    patch.object(remote, "capacity_there", return_value=full), \
                    patch.object(remote.offload_host, "capacity", return_value={**beyond, **changed}), \
                    patch("sys.stderr", new_callable=StringIO) as error:
                taken.clear()
                self.assertEqual(self.offer(taken).make(), 0)
                self.assertEqual(taken, ["mini"])
                self.assertIn("no Mac has spare capacity for gate now", error.getvalue())
        # With one other Mac the test is the same one: whichever Mac has such a slot has room.
        for here, there, expected in ((full, beyond, ["mini"]), (beyond, full, [])):
            with self.subTest(here=here["busy"]), farm_fixture.only("mini"), patch.object(remote, "reachable"), \
                    patch.object(remote, "capacity_there", return_value=there), \
                    patch.object(remote.offload_host, "capacity", return_value=here), contextlib.redirect_stderr(StringIO()):
                taken.clear()
                self.offer(taken).make()
                self.assertEqual(taken, expected)

    def test_a_retry_reads_this_mac_for_room_as_it_reads_the_others(self):
        lanes = {"unit": {"command": ["true"], "resource": "heavy"}}
        beyond = {**self.FREE, "busy": [0, 1, 2], "cpuBusy": 10.0, "sinceAdmission": 60.0, "settle": 30.0, "memory": 1}
        full = {**self.FREE, "busy": [0, 1, 2, 3, 4, 5]}
        with farm_fixture.only("mini", "studio"), patch.object(remote, "capacity_there", return_value=full), \
                patch.object(remote.offload_host, "capacity", return_value=beyond):
            macs, why = remote.retry_macs(("mini", "studio"), lanes, "unit")
            self.assertEqual(macs, [None])
            self.assertIn("this Mac, the one with spare capacity for unit", why)
            # One other Mac: the same test.
            macs, why = remote.retry_macs(("mini",), lanes, "unit")
            self.assertEqual(macs, [None])
            self.assertIn("this Mac, the one with spare capacity for unit: every guaranteed slot of mini is busy", why)
        with farm_fixture.only("mini"), patch.object(remote, "capacity_there", return_value=full), \
                patch.object(remote.offload_host, "capacity", return_value=full):
            macs, why = remote.retry_macs(("mini",), lanes, "unit")
            self.assertEqual(macs, ["mini", None])
            self.assertIn("every guaranteed slot of this Mac is busy (HEAVY_SLOTS=3)", why)

    def test_work_that_runs_on_no_other_mac_waits_on_the_first_with_room_else_the_first_reached(self):
        away = remote.Unreachable("mini cannot be reached", "wake it")
        full = {**self.FREE, "busy": [0, 1, 2]}
        reach = lambda host: (_ for _ in ()).throw(away) if host == "mini" else None
        heavy = {"command": ["true"], "resource": "heavy"}
        with patch.object(remote, "reachable", side_effect=reach), \
                patch.object(remote, "capacity_there", side_effect=lambda host: full if host == "studio" else self.FREE):
            # One Mac is asked nothing: the work goes there, and its failure says why if it cannot.
            self.assertEqual(remote.waiting_host(("mini",), heavy), "mini")
            self.assertEqual(remote.waiting_host(("mini", "studio", "rented"), heavy), "rented")
            self.assertEqual(remote.waiting_host(("mini", "studio"), heavy), "studio")
            # A foreground lane, whose wait is for the screen, takes the first Mac reached.
            self.assertEqual(remote.waiting_host(("mini", "studio", "rented")), "studio")
        with patch.object(remote, "reachable", side_effect=away):
            self.assertEqual(remote.waiting_host(("mini", "studio"), heavy), "mini")

    def test_a_retry_names_the_first_mac_with_room_and_else_this_mac_or_each_that_might_take_it(self):
        lanes = {"gate": {"command": ["true"], "resource": "heavy", "wholeHost": True}}
        busy, away = {**self.FREE, "busy": [0]}, remote.Unreachable("mini is asleep", "wake it")
        def read(readings): return lambda host: (_ for _ in ()).throw(readings[host]) if isinstance(readings[host], Exception) else readings[host]
        with farm_fixture.only(farm_fixture.mac("studio.local", "studio"), "mini", "rented"):
            hosts = ("studio.local", "mini", "rented")
            with patch.object(remote, "capacity_there", side_effect=read({"studio.local": busy, "mini": away, "rented": self.FREE})), \
                    patch.object(remote.offload_host, "capacity", return_value=busy):
                macs, why = remote.retry_macs(hosts, lanes, "gate")
                self.assertEqual(macs, ["rented"])
                self.assertTrue(why.startswith("rented, the one with spare capacity for gate: a whole-host lane needs "
                                               "every guaranteed slot of studio (HEAVY_SLOTS=3) free"), why)
                self.assertIn("a whole-host lane needs every guaranteed slot of this Mac (HEAVY_SLOTS=3) free", why)
            # Of the Macs with room, this Mac among them, the one with the most headroom under its own limit.
            under = lambda busy, limit: {**self.FREE, "cpuBusy": busy, "busyLimit": limit}
            several = read({"studio.local": under(60.0, 90), "mini": away, "rented": under(85.0, 90)})
            for here, chosen, said in ((under(30.0, 70), None, "this Mac, where gate would go: this Mac has the most "
                                        "headroom of the Macs with spare capacity, 40 points under its CPU limit: "
                                        "studio 30 points under its CPU limit, rented 5 points under its CPU limit"),
                                       (under(45.0, 70), "studio.local", "studio, where gate would go: studio has the "
                                        "most headroom of the Macs with spare capacity, 30 points under its CPU limit: "
                                        "this Mac 25 points under its CPU limit, rented 5 points under its CPU limit"),
                                       # Equal headroom: the Mac the farm lists comes before this Mac.
                                       (under(40.0, 70), "studio.local", "studio, where gate would go: studio has the "
                                        "most headroom of the Macs with spare capacity, 30 points under its CPU limit: "
                                        "this Mac 30 points under its CPU limit, rented 5 points under its CPU limit")):
                with self.subTest(here=here["cpuBusy"]), patch.object(remote, "capacity_there", side_effect=several), \
                        patch.object(remote.offload_host, "capacity", return_value=here):
                    self.assertEqual(remote.retry_macs(hosts, lanes, "gate"), ([chosen], said))
            loaded = read({"studio.local": busy, "mini": away, "rented": busy})
            with patch.object(remote, "capacity_there", side_effect=loaded), \
                    patch.object(remote.offload_host, "capacity", return_value=self.FREE):
                macs, why = remote.retry_macs(hosts, lanes, "gate")
                self.assertEqual(macs, [None])
                self.assertIn("this Mac, the one with spare capacity for gate: a whole-host lane needs every guaranteed "
                              "slot of studio (HEAVY_SLOTS=3) free", why)
                self.assertIn("mini's capacity cannot be read: mini is asleep", why)
            with patch.object(remote, "capacity_there", side_effect=loaded), \
                    patch.object(remote.offload_host, "capacity", return_value=busy):
                macs, why = remote.retry_macs(hosts, lanes, "gate")
                self.assertEqual(macs, ["studio.local", "rented", None])
                self.assertIn("whichever Mac admits gate first, since none has spare capacity for it", why)
                self.assertTrue(why.endswith("so each must settle"), why)
            # One Mac, given as it was before the farm could have more.
            with patch.object(remote, "capacity_there", side_effect=away):
                self.assertEqual(remote.retry_macs("mini", lanes, "gate"),
                                 ([None], "this Mac, since mini's capacity cannot be read: mini is asleep"))

    def test_macs_that_are_all_away_are_one_unreachable_farm(self):
        def away(host): raise remote.Unreachable(f"{host} cannot be reached", "wake it")
        offered = remote.Offer("gate", "`qk run --here gate`", lambda host, sent: 0)
        offered.hosts, offered.choosing = ("mini", "studio"), True
        with patch.object(remote, "reachable", side_effect=away), self.assertRaises(remote.Unreachable) as raised:
            offered.attempt()
        self.assertEqual(raised.exception.problem, "mini cannot be reached; studio cannot be reached")


class OfferAgainTests(unittest.TestCase):
    def test_repeated_declines_send_one_stable_request_age_and_release_the_context(self):
        seen = []
        def decline(host, sent):
            seen.append(resources.request_started())
            raise remote.Busy("all checkout slots are busy")
        offered = remote.Offer("work", "", decline)
        with farm_fixture.only("fake"), \
                patch.object(remote, "reachable"), contextlib.redirect_stderr(StringIO()):
            offered.make(fallback=False)
            offered.again()
            offered.again()
        self.assertEqual(seen, [offered.started] * 3)
        self.assertIsNone(resources._request_started.get())

    def test_remote_capacity_carries_elapsed_age_instead_of_the_dispatchers_wall_clock(self):
        reading = {"slots": 1, "slotsMax": 1, "busy": [], "busyLimit": 75}
        with resources.request_order(time.time() - 60), \
                patch.object(remote, "ask", return_value=reading) as ask:
            self.assertEqual(remote.capacity_there("fake"), reading)
        request = ask.call_args.args[1]
        self.assertGreaterEqual(request["requestAge"], 60)
        self.assertLess(request["requestAge"], 65)
        with patch.object(remote.offload_host, "capacity", return_value=reading) as capacity, \
                patch.object(remote.offload_host.time, "time", return_value=1000):
            self.assertEqual(remote.offload_host.answer({"capacity": True, "requestAge": 60}), reading)
        capacity.assert_called_once_with(diagnostic=False, before=940)
        with patch.object(remote, "ask", return_value=reading) as ask:
            remote.capacity_there("fake", started=940)
        self.assertEqual(ask.call_args.args[1], {"capacity": True, "requestStarted": 940})
        with patch.object(remote.offload_host, "capacity", return_value=reading) as capacity:
            remote.offload_host.answer({"capacity": True, "requestStarted": 940, "requestAge": 1})
        capacity.assert_called_once_with(diagnostic=False, before=940)

    """While the Macs are busy, another Mac that cannot be reached at one offer is asked at the next."""

    FREE = {"slots": 3, "slotsMax": 6, "busy": [], "busyLimit": 75}

    def offer(self):
        offered = remote.Offer("gate", "`qk run --here gate`", lambda host, sent: 0)
        offered.hosts, offered.host, offered.busy = ("fake",), "fake", "every checkout is in use"
        return offered

    def test_a_farm_mac_away_at_one_offer_is_asked_again_and_runs_the_work_once_back(self):
        away = remote.Unreachable("fake cannot be reached: ssh: Could not resolve hostname fake.local", "wake it")
        offered = self.offer()
        with patch.object(remote, "reachable", side_effect=[away, away, None]), \
                patch("sys.stderr", new_callable=StringIO) as error:
            self.assertIsNone(offered.again())
            # One offer that could not reach it does not make it unreachable (vocaro/queuekeeper#25).
            self.assertEqual((offered.away, offered.failed, offered.reprobe()), (None, 1, remote.REPROBE_WAIT))
            self.assertIsNone(offered.again())
            self.assertEqual((offered.busy, offered.away, offered.status),
                             ("every checkout is in use", away.problem, away.problem))
            self.assertEqual((offered.probes()["failed"], offered.reprobe()), (2, remote.REPROBE_WAIT_MAX))
            self.assertEqual(offered.again(), 0)
        self.assertEqual(error.getvalue().count("after 2 offers in a row could not reach it"), 1, error.getvalue())
        self.assertEqual((offered.busy, offered.away, offered.probes()), (None, None, None))

    def test_a_request_waiting_here_is_offered_to_a_farm_mac_that_was_away_when_it_began_and_is_reachable_later(self):
        """vocaro/queuekeeper#535: the placement is not once at request time. A request that began while the other Mac
        could not be reached waits in this Mac's queue and is offered to that Mac again, keeping its arrival."""
        away = remote.Unreachable("fake cannot be reached: ssh: Could not resolve hostname fake.local", "wake it")
        sent, waits, probes = [], [], []
        def send(host, kept):
            sent.append((host, resources.request_started()))
            return 0
        def admit(seconds):
            # This Mac's queue is full: nothing admits the request, whatever the bound.
            waits.append(seconds)
            return None
        def probe(host):
            probes.append(host)
            # Away for the first offer and the two after it, reachable from the fourth probe on.
            if len(probes) <= 3: raise away
        offered = remote.Offer("gate", "`qk run --here gate`", send, hosts=("fake",))
        with farm_fixture.only("fake"), patch.object(remote, "reachable", side_effect=probe), \
                patch("sys.stderr", new_callable=StringIO) as error:
            offered.make()
            # This Mac's capacity is not read here: the offers alone are under test.
            offered.choosing = False
            self.assertEqual((offered.busy, sent), (away.problem, []))
            self.assertEqual(remote.overflow(offered, admit, timeout=600), 0)
        # Each wait here is bounded by the time to the next probe, never the request's whole timeout.
        self.assertTrue(waits and all(seconds <= remote.REPROBE_WAIT_MAX for seconds in waits), waits)
        self.assertEqual(len(probes), 4, probes)
        # It went to the returned Mac once, with the arrival it had when it began.
        self.assertEqual(sent, [("fake", offered.started)])
        self.assertIn("is asked again within", error.getvalue())

    def test_a_whole_host_request_keeps_no_place_on_the_away_mac_and_takes_one_again_once_it_is_reached(self):
        """vocaro/queuekeeper#535: a whole-host lane waiting here holds a place in another Mac's queue only while a
        probe reaches that Mac; the offers go on whichever way the places stand."""
        away = remote.Unreachable("fake cannot be reached: it is asleep", "wake it")
        held = []
        class Stub:
            def __init__(self, *arguments, **keywords): held.append(("made", arguments[0]))
            def hold(self, skip=()): held.append(("hold", frozenset(skip)))
            def leave(self): held.append(("leave",))
            @contextlib.contextmanager
            def offering(self): yield
        probes = []
        def probe(host):
            probes.append(host)
            if len(probes) <= 3: raise away
            if len(probes) == 4: raise remote.Loaded("fake has no spare capacity")
        sent = []
        offered = remote.Offer("gate", "`qk run --here gate`", lambda host, kept: sent.append(host) or 0,
                               hosts=("fake",), whole_host=True)
        offered.place = resources.Place()
        offered.label = "gate"
        with farm_fixture.only("fake"), patch.object(remote, "reachable", side_effect=probe), \
                patch.object(remote, "Places", Stub), patch.object(remote, "capacity_there", return_value=self.FREE), \
                patch("sys.stderr", new_callable=StringIO):
            offered.make()
            offered.choosing = False
            try:
                self.assertEqual(remote.overflow(offered, lambda seconds: None, timeout=600), 0)
            finally:
                offered.place.leave()
        holds = [entry[1] for entry in held if entry[0] == "hold"]
        # Away: no place held there. Reached but full: a place is held, and the offers go on until it runs there.
        self.assertTrue(holds and holds[-1] == frozenset(), held)
        self.assertEqual(sent, ["fake"])

    def test_work_that_names_a_path_of_this_macs_alone_is_never_offered_again(self):
        """The negative control: a request that cannot run elsewhere has no offer to repeat."""
        offered = remote.Offer("the command", "`qk admit --here`", lambda host, kept: 0, "it names /private/tmp/x, "
                               "a path outside the checkout, which another Mac does not have", hosts=("fake",))
        with farm_fixture.only("fake"), patch.object(remote, "reachable") as reached, \
                patch("sys.stderr", new_callable=StringIO):
            offered.make()
            self.assertIsNone(offered.busy)
            self.assertIsNone(offered.again())
        reached.assert_not_called()

    def test_one_offer_that_cannot_reach_the_farm_mac_is_followed_by_another_and_recovers(self):
        """vocaro/queuekeeper#25: one probe that timed out kept another Mac out of rotation, said unreachable, until
        the next offer about six minutes on. Each failure in a row starts a count that a reached Mac ends."""
        slow = remote.Unreachable("fake cannot be reached: `ssh fake true` did not finish in 30s", "see")
        for recovered in (None, remote.Busy("every checkout is in use")):
            offered = self.offer()
            with self.subTest(recovered=recovered), patch.object(remote, "reachable", side_effect=[slow, recovered]), \
                    patch("sys.stderr", new_callable=StringIO):
                self.assertIsNone(offered.again())
                self.assertIsNone(offered.away)
                self.assertEqual(offered.status, None)
                self.assertEqual(offered.again(), 0 if recovered is None else None)
            self.assertEqual((offered.away, offered.failed, offered.failed_at), (None, 0, None))

    def test_a_queue_gate_that_loses_the_local_network_while_it_waits_stops_there(self):
        """historical issue 300: a worker whose session ends while its lane waits for any Mac."""
        lost = remote.NoLocalNetwork("fake cannot be reached: macOS holds itself responsible", remote.LOST_FIX)
        offered = self.offer()
        offered.queue_gate = True
        with patch.object(remote, "reachable", side_effect=lost), patch("sys.stderr", new_callable=StringIO) as error:
            self.assertEqual(remote.overflow(offered, lambda seconds: None, timeout=60), remote.LOST_ACCESS)
        self.assertEqual((offered.busy, offered.status), (None, remote.LOST_ACCESS))
        self.assertIn("queuekeeper: gate not run, here or there: fake cannot be reached", error.getvalue())
        # The negative controls: the wait goes on for a session's own qk run, and for another Mac that is only away.
        away = remote.Unreachable("fake cannot be reached: it is asleep", "wake it")
        for reason, gate in ((lost, False), (away, True)):
            offered = self.offer()
            offered.queue_gate = gate
            with self.subTest(reason=type(reason).__name__, gate=gate), patch.object(remote, "reachable", side_effect=reason), \
                    patch("sys.stderr", new_callable=StringIO):
                # The second offer in a row that cannot reach it is the one that counts it unreachable.
                self.assertIsNone(offered.again())
                self.assertIsNone(offered.again())
                self.assertEqual((offered.busy, offered.away), ("every checkout is in use", reason.problem))

    def test_a_farm_mac_that_can_no_longer_take_the_work_is_not_asked_again(self):
        # The negative control: what is no unreachable other Mac still ends the offers.
        offered = self.offer()
        with patch.object(remote, "reachable", side_effect=[remote.Unavailable("the lane names a physical device")]), \
                patch("sys.stderr", new_callable=StringIO) as error:
            self.assertIsNone(offered.again())
            self.assertIsNone(offered.again())
        self.assertIsNone(offered.busy)
        self.assertIn("waits for this Mac alone: the lane names a physical device", error.getvalue())

    def test_neither_mac_admitting_says_the_farm_mac_was_away(self):
        offered = self.offer()
        offered.away = "fake cannot be reached: it is asleep"
        with patch("sys.stderr", new_callable=StringIO) as error:
            self.assertEqual(remote.overflow(offered, lambda seconds: None, once=True), remote.BUSY)
        self.assertIn("no Mac admitted it now; fake cannot be reached: fake cannot be reached: it is asleep",
                      error.getvalue())

    def test_neither_mac_admitting_gives_this_macs_last_reason_after_the_farm_macs(self):
        said = "Resource queue busy on Mac-A: it waits behind a whole-host lane holding the host: gate; waited 5s; nothing ran"
        for refused, expected in [([TimeoutError("older"), TimeoutError(said)], f"; this Mac's last wait: {said}\n"),
                                  # The negative control: a caller with no reason recorded adds no clause.
                                  ([], "fake cannot be reached: it is asleep\n")]:
            offered = self.offer()
            offered.away = "fake cannot be reached: it is asleep"
            with self.subTest(refused=len(refused)), patch("sys.stderr", new_callable=StringIO) as error:
                self.assertEqual(remote.overflow(offered, lambda seconds: None, once=True, refused=refused), remote.BUSY)
                self.assertIn("fake cannot be reached", error.getvalue())
                self.assertTrue(error.getvalue().endswith(expected), error.getvalue())
                self.assertNotIn("older", error.getvalue())


class EarlierNameTests(unittest.TestCase):
    def test_the_source_names_each_old_name_only_where_it_refuses_it(self):
        # historical issue 58 removed these, and nothing reads one as it did: every line of the toolkit's
        # source that names one is part of its refusal. The directory Development/build-host, which `qk farm
        # add` moves, is not among them.
        old = re.compile(r"buildHost|BUILD_HOST|OLD_HOST_VARIABLE|build_host|build-host-only|build-host-unchecked")
        named = {}
        for path in sorted(path for source in source_paths(config.TOOLKIT_ROOT) for path in source.rglob("*.py")):
            for line in path.read_text().splitlines():
                if old.search(line): named.setdefault(path.name, []).append(line.strip())
        self.assertEqual(named, {
            "config.py": [
                '"""Refuse "buildHost", true or false, on any lane or group. It once sent a lane to another Mac, and',
                'marked = [name for name, lane in lanes.items() if isinstance(lane, dict) and "buildHost" in lane]',
                'raise ValueError(f"queuekeeper.json gives {named} \\"buildHost\\", which has been removed: every heavy "'],
            "cli.py": [
                'run.add_argument("--build-host-only", action="store_true", help=argparse.SUPPRESS)',
                "if args.build_host_only:",
                'raise ValueError("--build-host-only was --offload-only\'s former name, and is no "'],
            "reservations.py": [
                'recover.add_argument("--build-host-unchecked", metavar="REASON", help=argparse.SUPPRESS)',
                "if args.build_host_unchecked is not None:",
                'raise ValueError("--build-host-unchecked was --offload-unchecked\'s former name, "']})
        # The negative control: the pattern finds reads such as those the refusals replaced.
        for read in ['if lane.get("buildHost"):', 'os.environ.get("VOCARO_BUILD_HOST")', "if args.build_host_only:",
                     "unchecked = args.build_host_unchecked"]:
            self.assertTrue(old.search(read), read)


class ToolkitGapTests(unittest.TestCase):
    """qk remote says when the toolkit it sends lacks origin/main's commits (#209)."""

    def test_a_toolkit_behind_its_origin_main_is_named_and_a_current_one_is_not(self):
        with tempfile.TemporaryDirectory() as directory:
            origin, toolkit, seed = (Path(directory) / name for name in ("origin.git", "toolkit", "seed"))
            git(directory, "init", "-q", "--bare", "-b", "main", str(origin))
            git(directory, "clone", "-q", str(origin), str(seed))
            (seed / "a.txt").write_text("a\n")
            commit_all(seed)
            git(seed, "push", "-q", "origin", "HEAD:main")
            git(directory, "clone", "-q", str(origin), str(toolkit))
            self.assertIsNone(remote.toolkit_gap(toolkit))  # control: current
            land(seed, text="landed meanwhile\n")
            git(toolkit, "fetch", "-q", "origin")
            gap = remote.toolkit_gap(toolkit)
            self.assertIn(f"{toolkit} at {git(toolkit, 'rev-parse', '--short=12', 'HEAD')}, is 1 commit behind", gap)
            self.assertIn("needs newer toolkit code fails there", gap)
            git(toolkit, "update-ref", "-d", "refs/remotes/origin/main")
            self.assertIsNone(remote.toolkit_gap(toolkit))  # control: no origin/main to compare with


class ExclusiveOfferTests(unittest.TestCase):
    """remote.exclusive_offers, by a clock and sleep of the test's."""

    def setUp(self):
        self.now, self.slept, self.offers = 0.0, [], 0

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds

    def offers_until(self, admitted_at=None):
        def offer():
            self.offers += 1
            if admitted_at is not None and self.offers >= admitted_at: return 0
            raise remote.Busy("every slot of another Mac is not free")
        return offer

    def run_offers(self, offer, park_after=900):
        with contextlib.redirect_stderr(StringIO()) as error:
            status = remote.exclusive_offers("the command", offer, lambda: "parked", park_after=park_after,
                                             clock=lambda: self.now, sleep=self.sleep)
        return status, error.getvalue()

    def test_offers_double_their_gap_to_the_most_and_end_when_one_is_taken(self):
        status, said = self.run_offers(self.offers_until(admitted_at=6))
        self.assertEqual(status, 0)
        self.assertEqual(self.slept, [15, 30, 60, 120, 120])
        # Said once while the reason stays the same.
        self.assertEqual(said.count("holding no place in its queue"), 1)
        self.assertNotIn("takes its place", said)

    def test_work_still_declined_after_the_bound_takes_its_place_in_the_queue(self):
        status, said = self.run_offers(self.offers_until(), park_after=200)
        self.assertEqual(status, "parked")
        self.assertEqual(self.slept, [15, 30, 60, 95])
        self.assertIn("takes its place in another Mac's queue after 200s", said)

    def test_a_farm_mac_that_cannot_be_reached_or_is_misconfigured_ends_the_offers_as_before(self):
        for error in (remote.Unreachable("down", "wake it"), remote.Misconfigured("old Xcode", "update it")):
            with self.subTest(type(error).__name__):
                def offer():
                    raise error
                with self.assertRaises(type(error)):
                    self.run_offers(offer)


class ExclusiveRefusalTests(unittest.TestCase):
    LANES = {"lanes": {"gate": {"command": ["python3", "scripts/qk", "unittest", "--jobs", "8"], "resource": "heavy"},
                       "light": {"command": ["swift", "build"], "resource": "light", "compileFirst": ["swift", "package", "resolve"]},
                       "plain": {"command": ["make", "check"]},
                       "measure": {"command": ["scripts/benchmarks.sh"], "resource": "exclusive"},
                       "own": {"command": ["scripts/own.sh"], "resource": "self"},
                       "pair": {"parallel": ["gate", "light"]}}}

    def test_only_a_heavy_lane_command_word_for_word_is_refused(self):
        refused = lambda command: config.exclusive_refusal(self.LANES, command)
        self.assertIn("the gate lane's", refused(["python3", "scripts/qk", "unittest", "--jobs", "8"]))
        self.assertIn("the light lane's", refused(["swift", "build"]))
        self.assertIn("the light lane's", refused(["swift", "package", "resolve"]))
        self.assertIn("the plain lane's", refused(["make", "check"]))
        for allowed in (["python3", "scripts/qk", "unittest", "--jobs", "4"], ["scripts/benchmarks.sh"],
                        ["scripts/own.sh"], ["xcodebuild", "test-without-building"], ["python3", "scripts/qk"]):
            with self.subTest(allowed):
                self.assertIsNone(refused(allowed))
        self.assertIsNone(config.exclusive_refusal({}, ["make", "check"]))
