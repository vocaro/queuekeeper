"""The fake other Mac that the integration.test_remote modules dispatch to: stand-ins for ssh and the login shell,
git and project helpers, and the test case that sets them up (vocaro/queuekeeper#631)."""
import contextlib
from datetime import datetime, timedelta, timezone
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import cli, config, offload_host, remote, resources
from queuekeeper_apple import device_notifications
from queuekeeper_mobile import devices
from queuekeeper import waiting
import host_isolation
from test_support import apple_host
from host_isolation import stretched
from test_support import farm as farm_fixture

USES = ("queuekeeper_apple",)   # its devices and notification watch, and the fixture that registers them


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


def without_toolkit(test):
    """Mark a RemoteCase test that sends no toolkit to another Mac, so that its setUp copies none."""
    test.without_toolkit = True
    return test


class RemoteCase(unittest.TestCase):
    """The fixture of a dispatch test: a fake other Mac behind a fake ssh, a project with its lanes, each Mac's own
    records and queue, and, unless the test is marked without_toolkit, a committed copy of this toolkit to send. It has
    no test of its own; the test_remote modules' classes subclass it, and each helper here is one that several use."""

    def setUp(self):
        # A qk admit run in this process reads this process's standard input, and keeps its command here where that
        # could carry input (cli.redirected_stdin). The runner's may be anything, so each test has /dev/null
        # (vocaro/queuekeeper#653).
        inherited, null = os.dup(0), os.open(os.devnull, os.O_RDONLY)
        os.dup2(null, 0)
        os.close(null)
        self.addCleanup(os.close, inherited)
        self.addCleanup(os.dup2, inherited, 0)  # Cleanups run last first.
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
        # Copying and committing the toolkit is most of what a test's setup costs, so a test that sends none says so.
        # Its toolkit is a folder that is not there, so that one which comes to send it fails rather than sends this
        # checkout.
        if getattr(getattr(self, self._testMethodName), "without_toolkit", False):
            self.toolkit = base / "no-toolkit"
        else:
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

    def qk(self, *arguments):
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            status = cli.main(["--project", str(self.project), *arguments])
        return status, output.getvalue(), error.getvalue()

    def checkout(self, slot):
        return self.home / remote.ROOT / "checkouts/example" / str(slot) / "example"

    def landed_ahead(self):
        """origin/main one commit ahead of the toolkit checkout's HEAD, as a landing fetched and not yet
        followed leaves it; returns that commit and HEAD."""
        head = git(self.toolkit, "rev-parse", "HEAD")
        (self.toolkit / "landed.txt").write_text("landed meanwhile\n")
        upstream = commit_all(self.toolkit)
        git(self.toolkit, "update-ref", "refs/remotes/origin/main", upstream)
        git(self.toolkit, "reset", "-q", "--hard", head)
        return upstream, head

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

    def hold(self, key="iPhone", device=PHONE, owner="session-a"):
        record = devices.Record(self.record_here)
        revision = (record.entry(key) or {}).get("revision", 0)
        moment = lambda minutes: (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()
        return record.reserve(key, owner=owner, revision=revision, purpose="device run", release_by=moment(60),
                              device=device)

    def nothing_sent(self):
        return not (self.home / remote.ROOT / "repositories").exists()

    def leased(self, watches, status=0, *words):
        """`qk remote admit --device iPhone` of a command that counts its runs and exits with status, its devices'
        logs watched by watches; with words, those instead of admit's."""
        runs = Path(self.temp.name) / "runs"
        counting = [sys.executable, "-c", f"open({str(runs)!r}, 'a').write('x'); raise SystemExit({status})"]
        with patch.object(device_notifications, "watch", watches):
            result = self.qk("remote", *(words or ["admit", "--device", "iPhone", "--device-owner", "session-a",
                                                    "--", *counting]))
        return (*result, len(runs.read_text()) if runs.exists() else 0)

    def until_said(self, log, phrase, dispatcher):
        deadline = time.monotonic() + stretched(120)
        while phrase not in log.read_text() and dispatcher.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertIn(phrase, log.read_text())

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

    def records(self):
        directory = remote.dispatch_records()
        return sorted(directory.glob("*.json")) if directory.exists() else []

    def run_here(self, *arguments):
        """qk run, with this Mac's policy refresh, which would fetch GitHub, left out."""
        with patch.object(cli, "refresh_policy", return_value="policy"):
            return self.qk("run", *arguments)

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

    def waiting_there(self):
        """The requests waiting in the other Mac's queue, which its admission keeps."""
        try: queue = json.loads((Path(os.environ["FAKE_SLOTS"]) / resources.QUEUE).read_text())
        except (OSError, ValueError): return []
        return [waiter for waiter in queue.get("waiters", []) if waiter.get("request")]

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

    def until(self, condition, what):
        deadline = time.monotonic() + stretched(60)
        while not condition():
            self.assertLess(time.monotonic(), deadline, what)
            time.sleep(0.05)

    def mac_settings(self, where, **settings):
        """Write a Mac's own settings, or with none take them away: this Mac's ("HEAVY_SLOT_DIR") or the other Mac's
        ("FAKE_SLOTS"), beside each one's limits file (offload_host.mac_settings)."""
        path = Path(os.environ[where]) / offload_host.MAC_SETTINGS
        path.parent.mkdir(parents=True, exist_ok=True)
        if settings: path.write_text(json.dumps(settings))
        else: path.unlink(missing_ok=True)
        return path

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

    def admit_in(self, directory, *arguments):
        """qk admit run from directory, with this Mac's policy refresh left out."""
        previous = os.getcwd()
        os.chdir(directory)
        try:
            with patch.object(cli, "refresh_policy", return_value="policy"):
                return self.qk("admit", *arguments)
        finally:
            os.chdir(previous)
