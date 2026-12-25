import contextlib
from functools import partial
from io import StringIO
import json
from pathlib import Path
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, call, patch
SOURCE = Path(__file__).resolve().parents[2] / "src/python"
sys.path.insert(0, str(SOURCE))
from queuekeeper import processes, resources
import host_isolation
from host_isolation import stretched

# Starts each descendant in its own session, as Xcode starts DTServiceHub apart from xcodebuild's
# group, and exits 3 once each is ready and the supervisor has seen it under this root. A stop reaches it and
# its descendants by SIGTERM, so it starts them with the stop signals at their defaults.
ROOT = """
import os, signal, subprocess, sys, time
for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP): signal.signal(number, signal.SIG_DFL)
from pathlib import Path
here = Path(sys.argv[1])
children = [subprocess.Popen([sys.executable, "-c", code, str(here)], start_new_session=True).pid for code in sys.argv[2:]]
(here / "listing").write_text(" ".join(map(str, [os.getpid(), *children])))
(here / "listing").replace(here / "children")
while not all((here / name).exists() for name in ["adopted", *(f"ready-{pid}" for pid in children)]): time.sleep(0.01)
raise SystemExit(3)
"""
READY = "import os, signal, sys, time\nfrom pathlib import Path\nhere = Path(sys.argv[1])\n"
IGNORES_TERM = READY + "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n(here / f'ready-{os.getpid()}').touch()\ntime.sleep(120)"
HANDLES_TERM = READY + ("def stop(*_): (here / 'terminated').touch(); os._exit(0)\n"
                        "signal.signal(signal.SIGTERM, stop)\n(here / f'ready-{os.getpid()}').touch()\ntime.sleep(120)")
FINISHES = READY + ("parent = os.getppid()\n(here / f'ready-{os.getpid()}').touch()\n"
                    "while os.getppid() == parent: time.sleep(0.01)\n(here / 'finished').touch()")
# ROOT that starts /bin/cat with the command line of each stand-in. Its input stays open in the test
# process, so the stand-in runs until signaled and exits on EOF if the test ends before it is observed.
HELPERS_ROOT = ROOT.replace(
    'children = [subprocess.Popen([sys.executable, "-c", code, str(here)], start_new_session=True).pid for code in sys.argv[2:]]',
    'with (here / "stand-in-input").open("rb", buffering=0) as hold:\n'
    '    children = [subprocess.Popen([str(here / path)], executable="/bin/cat", stdin=hold,\n'
    '                                 start_new_session=True).pid for path in sys.argv[2:]]\n'
    'for child in children: (here / f"ready-{child}").touch()')
DTSERVICEHUB = "Xcode.app/Contents/SharedFrameworks/DVTInstrumentsFoundation.framework/Resources/DTServiceHub"
IBTOOLD = "Xcode.app/Contents/Developer/usr/bin/ibtoold"
XCODEBUILD = "Xcode.app/Contents/Developer/usr/bin/xcodebuild"
# ROOT that stays once its descendants are adopted, until a signal ends it.
STAYS = ROOT.replace("raise SystemExit(3)", "time.sleep(120)")
# Logs each SIGTERM and takes half a second to shut down after the first, as a test runner can.
COUNTS_TERM = READY + ("stopping = []\n"
                       "def stop(*_):\n    (here / 'terms').open('a').write('TERM\\n')\n    stopping.append(time.monotonic())\n"
                       "signal.signal(signal.SIGTERM, stop)\n"
                       "while not stopping or time.monotonic() - stopping[0] < 0.5: time.sleep(0.01)")
# Double forks a grandchild that leaves the root's process group but stays in its session, as a
# daemon can, and once its parent is reaped exits 5, or with "stays" waits for a stop. The
# grandchild runs until the test's directory goes, or with "ends" exits at once, which the root awaits.
ORPHANS = """
import os, sys, time
from pathlib import Path
here, how = Path(sys.argv[1]), sys.argv[2]
if os.fork() == 0:
    if os.fork() == 0:
        os.setpgid(0, 0)
        (here / "pid").write_text(str(os.getpid()))
        (here / "pid").replace(here / "orphan")
        began = time.monotonic()
        while how != "ends" and here.exists() and time.monotonic() - began < 120: time.sleep(0.05)
    os._exit(0)
os.wait()
while not (here / "orphan").exists(): time.sleep(0.01)
orphan = int((here / "orphan").read_text())
while how == "ends":
    try: os.getsid(orphan)
    except ProcessLookupError: break
    time.sleep(0.01)
(here / "orphaned").touch()
if how in ("stays", "times-out"): time.sleep(120)
raise SystemExit(5)
"""
# An admission owner that never settles: it records itself in the guard, as qk admit does, and
# ignores SIGTERM.
STUCK_OWNER = READY + """import json, subprocess
signal.signal(signal.SIGTERM, signal.SIG_IGN)
start = subprocess.run(["ps", "-p", str(os.getpid()), "-o", "lstart="], capture_output=True, text=True).stdout.strip()
Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard").write_text(json.dumps(
    {"vocaroEngineering": 1, "owners": {"stuck": {"pid": os.getpid(), "start": start, "label": "stuck"}}}))
(here / f'ready-{os.getpid()}').touch()
time.sleep(120)
"""
# On SIGTERM starts a child, as an admission starts its ps samples; as "owner" it first records
# itself in the guard. Once the supervisor has sampled that child twice, it leaves the guard and ends.
SAMPLES = READY + """import json, subprocess
role = "ROLE"
guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
def stop(*_):
    sample = subprocess.Popen([sys.executable, "-c", "import sys, time\\nfrom pathlib import Path\\n"
                               "while Path(sys.argv[1]).exists(): time.sleep(0.05)", str(here)])
    (here / f"sample-{role}.tmp").write_text(str(sample.pid))
    (here / f"sample-{role}.tmp").replace(here / f"sample-{role}")
signal.signal(signal.SIGTERM, stop)
if role == "owner":
    start = subprocess.run(["ps", "-p", str(os.getpid()), "-o", "lstart="], capture_output=True, text=True).stdout.strip()
    guard.write_text(json.dumps({"vocaroEngineering": 1, "owners": {"owner": {"pid": os.getpid(), "start": start}}}))
(here / f'ready-{os.getpid()}').touch()
while not (here / f"sampled-{role}").exists(): time.sleep(0.01)
if role == "owner": guard.unlink(missing_ok=True)
"""
# Runs a command in its own process group and, on SIGTERM, a cleanup that goes on until the test lets it end;
# with "registers" it says that it carries out its own stop. Each of the two records a SIGTERM it gets.
CLEANS_UP = READY + f"""import contextlib, subprocess
sys.path.insert(0, {str(SOURCE)!r})
from queuekeeper import processes
child = '''import os, signal, sys, time
from pathlib import Path
here, name = Path(sys.argv[1]), sys.argv[2]
def stop(*_): (here / f"signaled-{{name}}").touch(); os._exit(1)
signal.signal(signal.SIGTERM, stop)
(here / f"{{name}}.tmp").write_text(str(os.getpid()))
(here / f"{{name}}.tmp").replace(here / name)
while not (here / f"end-{{name}}").exists() and here.exists(): time.sleep(0.01)
(here / f"finished-{{name}}").touch()'''
stopped = []
signal.signal(signal.SIGTERM, lambda *_: stopped.append(True))
with processes.self_stopping() if "ROLE" == "registers" else contextlib.nullcontext():
    work = subprocess.Popen([sys.executable, "-c", child, str(here), "work"])
    while not (here / "work").exists(): time.sleep(0.01)
    (here / f"ready-{{os.getpid()}}").touch()
    while not stopped: time.sleep(0.01)
    if "ROLE" == "registers" and not (here / "strands").exists():
        (here / "end-work").touch()
        work.wait()
    if not (here / "strands").exists():
        subprocess.run([sys.executable, "-c", child, str(here), "cleanup"])
"""
# A lane's script that runs a nested admission, outlives a stop and records how the admission ended.
LANE = """
import signal, subprocess, sys
from pathlib import Path
signal.signal(signal.SIGTERM, lambda *_: None)
status = subprocess.call(sys.argv[2:])
Path(sys.argv[1], "status").write_text(str(status))
raise SystemExit(status)
"""
# A nested admission's command that takes longer than the outer supervisor's KILL_AFTER to end
# after SIGTERM, as DTServiceHub or a simulator's test runner can: it ends once that supervisor
# reports SIGKILL waiting, the cue "due". With "leaves" it first leaves a descendant in its
# session, as a daemon started between two samples does, which runs until the test's directory goes.
SLOW_TO_END = """
import os, signal, sys, time
from pathlib import Path
here, how = Path(sys.argv[1]), sys.argv[2]
if how == "leaves":
    if os.fork() == 0:
        if os.fork() == 0:
            os.setpgid(0, 0)
            (here / "orphan.tmp").write_text(str(os.getpid()))
            (here / "orphan.tmp").replace(here / "orphan")
            began = time.monotonic()
            while here.exists() and time.monotonic() - began < 120: time.sleep(0.05)
        os._exit(0)
    os.wait()
    while not (here / "orphan").exists(): time.sleep(0.01)
signal.signal(signal.SIGTERM, lambda *_: (here / "terminated").touch())
(here / "command.tmp").write_text(str(os.getpid()))
(here / "command.tmp").replace(here / "command")
began = time.monotonic()
while not (here / "due").exists() and time.monotonic() - began < 120: time.sleep(0.01)
"""
# The resource CLI, sampling only once its command is ready, so that a descendant the command
# left first is never observed, as if it had been left between two samples.
UNOBSERVING = """
import sys, time
from pathlib import Path
from queuekeeper import processes, resources
here, real = Path(sys.argv[1]), processes.snapshot
def unobserved():
    while not (here / "command").exists(): time.sleep(0.01)
    return real()
processes.snapshot = unobserved
raise SystemExit(resources.main(sys.argv[2:]))
"""
# A stand-in's 120 s life, and the 120 s backstop that ends one a failed test left, stretched by load: each
# outlasts the stretched bound on the stall it stands in for, however slowly the host runs.
IGNORES_TERM, HANDLES_TERM, STAYS, ORPHANS, STUCK_OWNER, SLOW_TO_END = (
    script.replace("time.sleep(120)", f"time.sleep({stretched(120)})").replace("began < 120", f"began < {stretched(120)}")
    for script in (IGNORES_TERM, HANDLES_TERM, STAYS, ORPHANS, STUCK_OWNER, SLOW_TO_END))


class ProcessTests(unittest.TestCase):
    def hold_stand_ins(self, directory):
        fifo = Path(directory) / "stand-in-input"
        os.mkfifo(fifo)
        return fifo.open("rb+", buffering=0)

    # supervise takes its kill_after when it is defined, so a test passes the grace it needs:
    # patching KILL_AFTER changes nothing, and with 10 s a loaded host failed these tests (#81).
    def outlive_the_root(self, directory, *descendants, root=ROOT, timeout=None, kill_after=processes.KILL_AFTER,
                         late=0, awaits=None, progress=None, bystanders=(), jumps=(), hold=False, **limits):
        """Supervise ROOT with these descendants; return its result or timeout, stderr and their start identities.

        late delays the first sample after the root is reaped by that many seconds, as a busy host
        can. With awaits, each sample after the stop's report waits for that file in directory, so
        that a descendant's SIGTERM handler runs however long the host takes to schedule it.
        The supervisor's clock moves on by each of jumps, in seconds, at one sample after another from the first
        without the root, so that a timeout or a grace long enough for any host is not waited out. With hold, that
        clock stands still until every descendant is adopted and ready, so that a timeout counts none of their startup."""
        ahead, left = [0], list(jumps)
        began, held = time.monotonic(), []
        roots, children, births = [], [], {}
        here = Path(directory)
        # ROOT publishes every child before it can leave them to launchd. Read only their
        # real identities and the root's, even in the final survivor census.
        cue = {"at": time.monotonic()}
        settled = False
        # The grace a test gives is a wait the supervisor makes on purpose, without a cue, so a stall is bounded
        # beyond it: a grace stretched by load at a test's start once outlasted the stall bound read later (#128).
        grace = limits.get("LINGER", processes.LINGER)
        stall = stretched(30)
        # The deadline checked between samples also needs a bound on each real ps call.
        run = partial(processes.subprocess.run, timeout=stall)
        def observed():
            # Bound a stall here, from the latest cue: the start, the root's listing of its
            # descendants, their adoption, each sample its progress monitor takes. A timeout bounds only
            # the root, so a lingering descendant must not hold the run until the test is stopped.
            if progress and timeout and progress.samples != cue.get("samples", 0) and time.monotonic() - began < timeout:
                # Under load samples come too far apart to count as quiet, for longer than the bound (#587). They
                # count only until the run's timeout, so that a supervisor that goes on sampling past it is caught.
                cue.update(samples=progress.samples, at=time.monotonic())
            if time.monotonic() - cue["at"] > grace + stall:
                self.fail("supervision stalled for 30 s past its grace, stretched by load")
            if awaits is not None and "stopping" in error.getvalue():
                while not (here / awaits).exists():
                    if time.monotonic() - cue["at"] > grace + stall:
                        self.fail(f"no {awaits} within 30 s, stretched by load, of the stop")
                    time.sleep(0.01)
            if not children:
                with contextlib.suppress(FileNotFoundError):
                    listed_root, *listed = map(int, (here / "children").read_text().split())
                    self.assertEqual(listed_root, roots[0])
                    children.extend(listed)
                    cue["at"] = time.monotonic()
            current = self.process_rows([*roots, *children, *bystanders], timeout=stall)
            root_pid = roots[0]
            if late and births and root_pid not in current and "late" not in cue:
                cue["late"] = True
                time.sleep(late)
            if children and all(current.get(pid, (None,))[0] == root_pid for pid in children):
                if not births: cue["at"] = time.monotonic()
                births.update({pid: current[pid][2] for pid in children})
                (here / "adopted").touch()
            if births and root_pid not in current and left: ahead[0] += left.pop(0)
            return current
        def now():
            if hold and not held:
                if not (births and all((here / f"ready-{pid}").exists() for pid in children)): return began + ahead[0]
                held.append(time.monotonic() - began)
            return time.monotonic() - sum(held) + ahead[0]
        def cleanup():
            if settled or not births: return
            current = self.process_rows(births, timeout=stall)
            for pid, birth in births.items():
                if current.get(pid, (0, 0, None))[2] == birth:
                    with contextlib.suppress(ProcessLookupError): os.kill(pid, signal.SIGKILL)
        self.addCleanup(cleanup)
        with patch.object(processes, "snapshot", observed), contextlib.redirect_stderr(StringIO()) as error, \
             patch.object(processes.subprocess, "run", run), patch.dict(processes.__dict__, limits), \
             patch.object(processes, "time", wraps=time) as clock:
            clock.monotonic.side_effect = now
            try: result = processes.supervise([sys.executable, "-c", root, directory, *descendants], cwd=directory,
                                                timeout=timeout, on_start=roots.append, kill_after=kill_after,
                                                **({"progress": progress} if progress else {}))
            except TimeoutError as expired: result = expired
            current = self.process_rows(births, timeout=stall)
        self.assertEqual({pid for pid, birth in births.items() if current.get(pid, (0, 0, None))[2] == birth}, set())
        settled = True
        return result, error.getvalue(), births

    def test_bounded_stops_its_whole_group_at_its_timeout_and_otherwise_keeps_the_status_and_output(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "child.pid"
            # A descendant that ignores SIGTERM, so that only the group's SIGKILL ends it.
            stubborn = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
            script = (f"import pathlib, subprocess, sys, time\nchild = subprocess.Popen([sys.executable, '-c', {stubborn!r}])\n"
                      f"pathlib.Path({str(marker)!r}).write_text(str(child.pid))\nprint('started', flush=True)\ntime.sleep(60)")
            began = time.monotonic()
            # Fixed: the 10 s timeout is the behavior under test, and the script's 60 s outlasts it; only the
            # ceiling on the stop and the wait for the descendant's end stretch.
            status, output = processes.bounded([sys.executable, "-c", script], timeout=10, kill_after=1)
            self.assertIsNone(status)
            self.assertLess(time.monotonic() - began, stretched(30))
            self.assertIn("started", output)
            child = int(marker.read_text())
            deadline = time.monotonic() + stretched(10)
            while time.monotonic() < deadline:
                try: os.kill(child, 0)
                except ProcessLookupError: break
                time.sleep(0.05)
            else:
                self.fail(f"descendant {child} outlived the group's SIGKILL")
        # The positive control: a command that ends in time keeps its status and output.
        self.assertEqual(processes.bounded([sys.executable, "-c", "print('done'); raise SystemExit(4)"],
                                           timeout=stretched(60)),
                         (4, "done\n"))

    def test_a_command_that_exits_while_a_stop_condition_is_checked_keeps_its_status(self):
        with tempfile.TemporaryDirectory() as directory:
            finish = Path(directory) / "finish"
            command = [sys.executable, "-c", "from pathlib import Path; import sys, time\n"
                       "while not Path(sys.argv[1]).exists(): time.sleep(0.01)\n"
                       "raise SystemExit(4)", str(finish)]
            popen = subprocess.Popen
            child = None

            def launch(arguments, *args, **kwargs):
                nonlocal child
                started = popen(arguments, *args, **kwargs)
                if arguments == command:
                    child = started
                return started

            def stop_when():
                if child is None:
                    return None
                finish.touch()
                child.wait(timeout=stretched(15))
                return processes.ScreenLocked({"state": "locked"})

            with patch.object(processes.subprocess, "Popen", side_effect=launch):
                self.assertEqual(processes.supervise(command, cwd=directory, timeout=stretched(30),
                                                     stop_when=stop_when), 4)
            self.assertTrue(finish.exists())

    def process_rows(self, pids, *, timeout):
        """Read real process identities for the PIDs a fixture owns or has observed."""
        if not pids: return {}
        rows = subprocess.run(["ps", "-o", "pid=,ppid=,pgid=,lstart=", "-p", ",".join(map(str, sorted(pids)))],
                              capture_output=True, text=True, timeout=timeout).stdout
        return {int(parts[0]): (int(parts[1]), int(parts[2]), parts[3])
                for parts in (line.split(maxsplit=3) for line in rows.splitlines()) if len(parts) == 4}

    def own_tree(self, *pinned):
        """A processes.snapshot of this test's own process tree and of the PIDs each of pinned lists, a file of PIDs:
        a listing of every process on the Mac is slow at a gate's start. The pinned ones
        are the run's descendants that its root's end leaves to launchd, outside this tree."""
        def listing():
            children = {}
            for line in subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True,
                                       timeout=stretched(60)).stdout.splitlines():
                pid, parent = map(int, line.split())
                children.setdefault(parent, []).append(pid)
            found, pending = set(), [os.getpid()]
            while pending:
                pid = pending.pop()
                if pid not in found: found.add(pid); pending.extend(children.get(pid, []))
            for path in pinned:
                with contextlib.suppress(FileNotFoundError): found.update(map(int, path.read_text().split()))
            return self.process_rows(found, timeout=stretched(60))
        return listing

    def started(self, pid):
        """When pid started, as ps prints it (lstart) with its spacing collapsed, or None once it has ended."""
        return " ".join(subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                                       timeout=stretched(60)).stdout.split()) or None

    def gone(self, pid, start):
        """Whether the process that started then as pid has ended and been reaped, within 10 s stretched by load."""
        deadline = time.monotonic() + stretched(10)
        while time.monotonic() < deadline:
            if self.started(pid) != start: return True
            time.sleep(0.05)
        return False

    def test_bounded_stops_descendants_in_groups_and_sessions_of_their_own_at_its_timeout_and_nothing_else(self):
        # As swiftpm-testing-helper runs below `swift test` in a group of its own (#387): one helper makes a session
        # of its own and ends on SIGTERM, the other a process group of its own, ignores SIGTERM and has a child of
        # its own. The root ends on SIGTERM, which leaves both to launchd.
        helper = ("import os, signal, subprocess, sys, time\nfrom pathlib import Path\nhere = Path(sys.argv[1])\nchild = ''\n"
                  "if sys.argv[2] == 'session': os.setsid()\n"
                  "else:\n    os.setpgid(0, 0); signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                  f"    child = subprocess.Popen(['/bin/sleep', '{stretched(120)}']).pid\n"
                  f"(here / f'ready-{{os.getpid()}}').write_text(f'{{os.getpid()}} {{child}}')\ntime.sleep({stretched(120)})")
        root = ("import os, subprocess, sys, time\nfrom pathlib import Path\nhere = Path(sys.argv[1])\n"
                f"helpers = [subprocess.Popen([sys.executable, '-c', {helper!r}, str(here), kind]).pid "
                "for kind in ('session', 'group')]\n"
                "ready = [here / f'ready-{pid}' for pid in helpers]\n"
                "while not all(path.exists() and path.read_text() for path in ready): time.sleep(0.01)\n"
                "(here / 'listing').write_text(' '.join(path.read_text() for path in ready))\n"
                "print('started', flush=True)\n(here / 'listing').replace(here / 'descendants')\n"
                f"time.sleep({stretched(120)})")
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory)
            # The negative control: a process of this test's own, beside the run in the listing, that is no
            # descendant of it.
            bystander = subprocess.Popen(["/bin/sleep", str(stretched(120))], start_new_session=True)
            self.addCleanup(bystander.wait)
            self.addCleanup(bystander.kill)
            listing = self.own_tree(here / "descendants")
            # Each helper and the helper's child, by PID and start as first listed, for the assertions and a cleanup
            # that never signals a PID taken over since. Before the root's listing is available, keep discovering its
            # children by parent so a startup failure can still be cleaned up.
            descendants, seen = set(), {}
            census_limit = stretched(60)
            def snapshot():
                if not descendants:
                    with contextlib.suppress(FileNotFoundError):
                        descendants.update(map(int, (here / "descendants").read_text().split()))
                if descendants:
                    current = self.process_rows(descendants | {bystander.pid}, timeout=census_limit)
                else:
                    current = listing()
                seen.update({pid: " ".join(current[pid][2].split()) for pid in descendants if pid in current and pid not in seen})
                return current
            def cleanup():
                for pid, start in seen.items():
                    if self.started(pid) == start:
                        with contextlib.suppress(ProcessLookupError): os.kill(pid, signal.SIGKILL)
            self.addCleanup(cleanup)
            # The timeout expires as soon as the root and its helpers are ready; that it expires is what is tested.
            # A stop that never comes makes the wait read the clock, as the test processes' own waits do.
            timeout = stretched(60)
            with patch.object(processes, "snapshot", snapshot), patch.object(processes, "time", wraps=time) as clock:
                clock.monotonic.side_effect = lambda: time.monotonic() + (timeout if (here / "descendants").exists() else 0)
                status, output = processes.bounded([sys.executable, "-c", root, directory], timeout=timeout,
                                                   kill_after=1, stop=lambda: False)
                # Listed by the test too, so that a run that never listed them still leaves none to the cleanup.
                snapshot()
            self.assertIsNone(status)
            self.assertIn("started", output)
            self.assertEqual(len(seen), 3, f"both helpers and the group helper's child were listed: {seen}")
            for pid, start in seen.items():
                self.assertTrue(self.gone(pid, start), f"descendant {pid} outlived the timed-out run")
            self.assertIsNone(bystander.poll(), "a process that is no descendant of the run was stopped")

    def test_a_slow_census_before_sigkill_does_not_spend_the_descendants_kill_wait(self):
        child = Mock(pid=100, returncode=None)
        descendant = 101
        row = (1, descendant, "birth")
        root_row = (1, child.pid, "root")
        clock = Mock(wraps=time)
        clock.monotonic.return_value = 0
        killed = []
        samples = 0

        def snapshot():
            nonlocal samples
            samples += 1
            if samples == 1:
                return {child.pid: root_row, descendant: (child.pid, descendant, "birth")}
            if not killed:
                clock.monotonic.return_value = processes.KILL_WAIT + 1
                return {descendant: row}
            return {}

        def kill(pid, number):
            if number == signal.SIGKILL:
                killed.append(pid)

        with patch.object(processes, "snapshot", snapshot), patch.object(processes, "time", clock), \
             patch.object(processes.os, "kill", kill), patch.object(processes.os, "killpg"):
            processes.end_tree(child, kill_after=0)
        self.assertEqual(killed, [descendant])
        child.wait.assert_called_once_with(timeout=processes.KILL_WAIT)

    def test_bounded_stops_its_root_and_keeps_a_cleanup_failure(self):
        for stopping in (None, lambda: False):
            with self.subTest(stopping=stopping), patch.object(processes.subprocess, "Popen") as launch, \
                 patch.object(processes, "waited", side_effect=subprocess.TimeoutExpired("run", 1)), \
                 patch.object(processes, "end_tree", side_effect=RuntimeError("a descendant is still running")), \
                 patch.object(processes, "stop") as stop_root:
                with self.assertRaisesRegex(RuntimeError, "a descendant is still running"):
                    processes.bounded(["run"], timeout=1, stop=stopping)
                stop_root.assert_called_once_with(launch.return_value)

    def test_bounded_leaves_the_descendants_of_a_run_that_ends_in_time_as_they_are(self):
        # The control: only a timeout lists or stops descendants; a daemon a passing command starts keeps running.
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "child.pid"
            script = (f"import pathlib, subprocess\nchild = subprocess.Popen(['/bin/sleep', '{stretched(120)}'], "
                      f"start_new_session=True)\npathlib.Path({str(marker)!r}).write_text(str(child.pid))\nprint('done')")
            with patch.object(processes, "snapshot", side_effect=AssertionError("listed")) as listed:
                self.assertEqual(processes.bounded([sys.executable, "-c", script], timeout=stretched(60)), (0, "done\n"))
            listed.assert_not_called()
            child = int(marker.read_text())
            start = self.started(child)
            self.assertIsNotNone(start, "the passing command's daemon was stopped")
            def cleanup():
                if self.started(child) == start:
                    with contextlib.suppress(ProcessLookupError): os.kill(child, signal.SIGKILL)
            self.addCleanup(cleanup)

    def test_descendants_that_outlive_the_root_are_reported_then_stopped_keeping_its_status(self):
        with tempfile.TemporaryDirectory() as directory:
            # The first sample after the root ends comes past LINGER and kill_after together, as a
            # busy host's can; SIGTERM must still come first. The sample after it waits for the
            # handler to run, so that how soon the host schedules it does not matter (#90).
            # Fixed: the 0.2 s grace and 0.5 s kill_after are the behavior under test, and awaits holds the
            # samples after the stop for the handler however slowly the host runs.
            result, error, births = self.outlive_the_root(directory, IGNORES_TERM, HANDLES_TERM, LINGER=0.2, kill_after=0.5,
                                                          late=1, awaits="terminated")
            self.assertEqual(result, 3)
            # SIGTERM came first, so a process that handles it can end cleanly.
            self.assertTrue((Path(directory) / "terminated").exists())
            root = int((Path(directory) / "children").read_text().split()[0])
            self.assertIn("stopping 2 process(es)", error)
            for pid in births:
                # Each descendant calls setsid just after fork, so a sample in between first sees it
                # in the root's group: on a busy host it can.
                self.assertTrue(any(f"{pid} with parent {root}, group {group}" in error for group in (pid, root)), error)
            self.assertIn("PPID", error)

    def test_a_root_that_exits_in_time_keeps_its_status_when_its_timeout_expires_during_the_grace(self):
        with tempfile.TemporaryDirectory() as directory:
            # The root exits at once; its timeout expires before the grace stops the descendant. The root starts
            # two interpreters first, which on a busy host took more than 2 s, so both limits are long, and the
            # clock passes the timeout at the second sample without the root and the end of the grace at the third.
            timeout, grace = stretched(100), stretched(150)
            result, error, _births = self.outlive_the_root(directory, IGNORES_TERM, timeout=timeout, LINGER=grace,
                                                           jumps=(0, timeout + 1, grace - timeout), kill_after=0.5)
            self.assertEqual(result, 3)
            self.assertIn("stopping 1 process(es)", error)

    def test_a_root_that_exits_before_a_delayed_sample_keeps_its_status(self):
        # Wait for the exit without reaping it, then model a sample that returns past the deadline.
        roots = []
        with tempfile.TemporaryDirectory() as directory, patch.object(processes, "time", wraps=time) as clock:
            clock.monotonic.return_value = 0

            def delayed():
                if clock.monotonic.return_value == 0:
                    deadline = time.monotonic() + stretched(10)
                    while True:
                        event = os.waitid(os.P_PID, roots[0], os.WEXITED | os.WNOHANG | os.WNOWAIT)
                        if event is not None:
                            self.assertEqual((event.si_code, event.si_status), (os.CLD_EXITED, 0))
                            break
                        if time.monotonic() >= deadline:
                            self.fail("the root did not exit before the sample's wait limit")
                        time.sleep(0.01)
                    clock.monotonic.return_value = 61
                return {}

            with patch.object(processes, "snapshot", delayed), contextlib.redirect_stderr(StringIO()) as error:
                result = processes.supervise(["/usr/bin/true"], cwd=directory, timeout=60, on_start=roots.append)
            self.assertEqual(result, 0)
            self.assertNotIn("timed out", error.getvalue())

    def test_xcodes_own_programs_left_to_launchd_are_stopped_without_the_grace(self):
        with tempfile.TemporaryDirectory() as directory, self.hold_stand_ins(directory):
            # Fixed: a grace of 600 s, which the run must not wait; the bound on it stretches by load.
            began = time.monotonic()
            result, error, births = self.outlive_the_root(directory, DTSERVICEHUB, IBTOOLD, root=HELPERS_ROOT,
                                                          LINGER=600, kill_after=0.5)
            self.assertLess(time.monotonic() - began, stretched(30))
            self.assertEqual(result, 3)
            self.assertIn("stopping 2 Xcode program(s) that launchd adopted when the command", error)
            self.assertIn("without waiting 600s, with SIGTERM, then SIGKILL after 0.5s", error)
            self.assertIn(str(Path(directory) / DTSERVICEHUB), error)
            self.assertEqual(len(births), 2)

    def test_anything_else_still_running_keeps_the_whole_grace_for_all(self):
        for name, descendants in (("beside a process of its own", (DTSERVICEHUB, "ordinary-program")),
                                  ("xcodebuild itself", (XCODEBUILD,)),
                                  ("a process of its own", ("ordinary-program",))):
            with self.subTest(name), tempfile.TemporaryDirectory() as directory, self.hold_stand_ins(directory):
                # Fixed: waiting out the grace is the behavior under test. Only the stall bound stretches.
                grace = 2
                began = time.monotonic()
                with patch.object(processes, "xcode_helper", wraps=processes.xcode_helper) as classify:
                    result, error, _births = self.outlive_the_root(directory, *descendants, root=HELPERS_ROOT,
                                                                   LINGER=grace, kill_after=0.5)
                self.assertGreaterEqual(time.monotonic() - began, grace)
                self.assertEqual(result, 3)
                self.assertIn(f"stopping {len(descendants)} process(es) still running {grace:g}s after the command",
                              error)
                self.assertNotIn("Xcode program", error)
                if XCODEBUILD in descendants:
                    self.assertIn(call(1, str(Path(directory) / XCODEBUILD)), classify.call_args_list)

    def test_an_xcode_helper_is_a_program_inside_an_xcode_that_launchd_adopted_other_than_xcodebuild(self):
        hub = "/Applications/Xcode.app/Contents/SharedFrameworks/DVTInstrumentsFoundation.framework/Resources/DTServiceHub"
        for parent, command, expected in (
                (1, hub, True),
                (1, "/Applications/Xcode.app/Contents/Developer/usr/bin/ibtoold --sending-client-environment", True),
                (1, "/Applications/Xcode-beta.app/Contents/Developer/usr/bin/ibtoold", True),
                (4242, hub, False),
                (1, "/Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild test-without-building", False),
                (1, "/Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild", False),
                (1, f"/usr/bin/python3 {hub}", False),
                (1, "/Applications/MyXcode.app/Contents/MacOS/tool", False),
                (1, "/Applications/Xcode.app.old/Contents/MacOS/tool", False),
                (1, None, False), (1, "", False)):
            with self.subTest(parent=parent, command=command):
                self.assertEqual(processes.xcode_helper(parent, command), expected)

    def test_a_descendant_that_ends_within_the_grace_is_awaited_and_never_signaled(self):
        with tempfile.TemporaryDirectory() as directory:
            # The grace stretches by load: the descendant must end within it.
            result, error, _births = self.outlive_the_root(directory, FINISHES, LINGER=stretched(30))
            self.assertEqual(result, 3)
            self.assertTrue((Path(directory) / "finished").exists())
            self.assertEqual(error, "")

    def test_nonzero_exit_status_and_output_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "run.log"
            result = processes.run([sys.executable, "-c", "print('observed'); raise SystemExit(7)"],
                                   cwd=directory, log_path=log)
            self.assertEqual(result, 7)
            self.assertEqual(log.read_text().strip(), "observed")

    def test_a_command_that_cannot_start_raises_not_started(self):
        with tempfile.TemporaryDirectory() as directory:
            unexecutable = Path(directory) / "script.sh"
            unexecutable.write_text("#!/bin/sh\nexit 0\n")
            cases = [([str(Path(directory) / "missing")], directory), ([str(unexecutable)], directory),
                     ([sys.executable, "-c", "pass"], str(Path(directory) / "absent"))]
            for command, cwd in cases:
                with self.subTest(command=command, cwd=cwd):
                    with self.assertRaises(processes.NotStarted) as raised:
                        processes.supervise(command, cwd=cwd)
                    self.assertIsInstance(raised.exception, OSError)

    def test_on_start_runs_before_the_command_and_the_command_is_otherwise_the_same(self):
        with tempfile.TemporaryDirectory() as directory:
            ran = Path(directory) / "ran"
            seen = []
            script = f"(/usr/bin/yes; echo $? >{directory}/pipe) | /usr/bin/head -n 1 >/dev/null; " \
                     f"/usr/bin/env >{directory}/env; /bin/ls /dev/fd >{directory}/fds; echo \"$0 $*\" >{ran}"
            command = ["sh", "-c", script, "zero", "one two"]
            environment = {"PATH": "/bin:/usr/bin", "QUEUEKEEPER_TEST": "kept"}
            def run(**options):
                self.assertEqual(processes.supervise(command, cwd=directory, env=environment, **options), 0)
                return {name: (Path(directory) / name).read_text() for name in ("pipe", "env", "fds", "ran")}
            bare = run()
            ran.unlink()
            def on_start(pid):
                # Long enough for a command that was not held to have written its file. Fixed: a window in which
                # nothing may happen, which load can only make pass.
                time.sleep(1)
                seen.append((pid, ran.exists()))
            self.assertEqual(run(on_start=on_start), bare)
            [(pid, early)] = seen
            self.assertFalse(early)
            self.assertGreater(pid, 0)
            # sh keeps an ignored SIGPIPE from its children, so yes shows the disposition it got.
            self.assertEqual(bare["pipe"].strip(), str(128 + signal.SIGPIPE))
            self.assertEqual(bare["ran"].strip(), "zero one two")

    def test_a_command_that_cannot_start_after_on_start_is_not_started(self):
        with tempfile.TemporaryDirectory() as directory:
            unexecutable = Path(directory) / "script.sh"
            unexecutable.write_text("#!/bin/sh\nexit 0\n")
            for command in [str(Path(directory) / "missing")], [str(unexecutable)]:
                with self.subTest(command=command), self.assertRaises(processes.NotStarted) as raised:
                    processes.supervise(command, cwd=directory, on_start=lambda pid: None)
                self.assertIn("did not start", str(raised.exception))

    def test_an_on_start_that_raises_runs_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            ran = Path(directory) / "ran"
            def on_start(pid):
                # Long enough for a command that was not held to have written its file. Fixed: a window in which
                # nothing may happen, which load can only make pass.
                time.sleep(1)
                raise ValueError("refused")
            with self.assertRaisesRegex(ValueError, "refused"):
                processes.supervise([sys.executable, "-c", f"open({str(ran)!r}, 'w')"], cwd=directory, on_start=on_start)
            self.assertFalse(ran.exists())

    def test_a_stall_stops_the_owned_tree_but_leaves_an_unrelated_process_alive(self):
        from queuekeeper import progress
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory)
            log = here / "lane.log"
            log.touch()
            monitor = progress.Monitor({"seconds": 1, "action": "stop"}, log, here / "progress.json")
            unrelated = processes.subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                                                   start_new_session=True, stderr=processes.subprocess.DEVNULL)
            self.addCleanup(processes.stop, unrelated)
            # Fixed: the one-second quiet interval and SIGTERM grace are tested. Only begin
            # observing once the root's own handshake proves the supervisor saw both descendants.
            def readings(identities, *, unavailable=None, **_options):
                if not (here / "adopted").exists(): return None
                return {pid: (start, 0) for pid, start in identities.items()}
            with patch.object(progress, "cpu", side_effect=readings):
                result, error, births = self.outlive_the_root(directory, IGNORES_TERM, HANDLES_TERM, root=STAYS,
                    progress=monitor, timeout=stretched(30), kill_after=0.5, awaits="terminated", bystanders=(unrelated.pid,))
            self.assertIsInstance(result, processes.Stalled, error)
            self.assertEqual(len(births), 2)
            self.assertTrue((here / "terminated").exists(), "the ordinary TERM handler must run before KILL")
            self.assertIsNone(unrelated.poll(), "an unrelated process must remain untouched")
            self.assertIn("stalled:", error)
            self.assertIn("wait unknown", error)

    def test_a_timeout_is_not_a_successful_terminal_result(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(TimeoutError):
                # Fixed: the 0.1 s timeout is the behavior under test, and the 30 s sleep outlasts it.
                processes.run([sys.executable, "-c", "import time; time.sleep(30)"],
                              cwd=directory, log_path=Path(directory)/"run.log", timeout=0.1)

    def test_only_an_explicit_primary_controller_can_exclude_its_cpu(self):
        from queuekeeper import progress
        # CPU is deterministic; real owned processes still exercise root identity, stop,
        # descendant cleanup and the final verdict. The primary's polling advances CPU,
        # while a working descendant must keep the entire command alive under either policy.
        for primary, working in ((False, "primary"), (True, "primary"), (True, "descendant")):
            with self.subTest(primaryControl=primary, working=working), tempfile.TemporaryDirectory() as directory:
                here = Path(directory)
                log = here / "lane.log"
                log.touch()
                monitor = progress.Monitor({"seconds": 1, "action": "stop", "primaryControl": primary},
                                           log, here / "progress.json")
                seen, ticks = [], [0]
                def readings(identities, *, unavailable=None, **_options):
                    if not (here / "adopted").exists(): return None
                    ticks[0] += 1
                    root, descendant, *_ = map(int, (here / "children").read_text().split())
                    seen.append((root, set(identities)))
                    # Only samples at least one INTERVAL apart add to this, so a command none of whose CPU
                    # counted has stalled before it reads 2.
                    if monitor.observed_seconds >= 2: (here / "observed").touch()
                    active = root if working == "primary" else descendant
                    return {pid: (start, ticks[0] if pid == active else 0) for pid, start in identities.items()}
                should_stop = primary and working == "primary"
                # A root that is to pass stays until the monitor has gone on observing past its 1 s quiet interval, and
                # says so, rather than for a set time that its startup shares with the run's timeout (#587).
                root = STAYS if should_stop else ROOT.replace(
                    "raise SystemExit(3)", "while not (here / 'observed').exists(): time.sleep(0.01)")
                with patch.object(progress, "cpu", side_effect=readings):
                    result, error, births = self.outlive_the_root(directory, HANDLES_TERM, HANDLES_TERM,
                        root=root, progress=monitor, timeout=stretched(60), kill_after=0.5,
                        # Progress is observed only until the root exits: the grace after it decides nothing here.
                        LINGER=0.2, awaits="terminated" if should_stop else None)
                self.assertEqual(len(births), 2)
                self.assertTrue(seen)
                self.assertTrue(all((root not in work) == primary for root, work in seen))
                if should_stop:
                    self.assertIsInstance(result, processes.Stalled, error)
                else:
                    self.assertEqual(result, 0, error)
                    self.assertGreaterEqual(monitor.observed_seconds, 2)

    def test_an_explicit_controller_without_workers_is_unobservable_not_stalled(self):
        from queuekeeper import progress
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory)
            status = here / "progress.json"
            settings = {"seconds": 1, "action": "stop", "primaryControl": True}
            self.assertEqual(processes.run([sys.executable, "-c", "import time; time.sleep(2)"],
                cwd=directory, log_path=here / "run.log", progress_path=status,
                timeout=stretched(10), stall=settings), 0)
            recorded = json.loads(status.read_text())
            self.assertGreater(recorded["samples"], 0)
            self.assertEqual(recorded["unobservableSamples"], recorded["samples"])
            self.assertIsNone(recorded["quietSeconds"])
            self.assertEqual(recorded["state"], "exit-0")

    def test_a_timeout_stops_descendants_with_sigterm_then_sigkill_and_raises_timed_out_once_they_end(self):
        with tempfile.TemporaryDirectory() as directory:
            # The root stays until the timeout ends it; one descendant handles SIGTERM, one ignores it. The
            # supervisor's clock stands still until both have set their handlers and been adopted, so that the
            # timeout, the behavior under test, counts none of their startup (#587).
            result, error, _births = self.outlive_the_root(directory, IGNORES_TERM, HANDLES_TERM, root=STAYS,
                                                           timeout=1, hold=True, kill_after=0.5)
            self.assertIsInstance(result, processes.TimedOut)
            self.assertTrue((Path(directory) / "terminated").exists())
            self.assertIn("timed out after 1s; sending SIGTERM", error)

    def test_a_cancel_ends_the_command_as_a_timeout_does_and_says_it_was_canceled(self):
        """The merge queue throws away a gate stacked on a batch that did not land: a set
        cancel ends the command and raises Canceled, a TimedOut; one never set leaves the command's status."""
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(StringIO()) as said:
            cancel = threading.Event()
            threading.Timer(0.2, cancel.set).start()
            began = time.monotonic()
            with self.assertRaises(processes.Canceled) as raised:
                # Fixed: the 30 s sleep outlasts the 0.2 s cancel under any load.
                processes.run([sys.executable, "-c", "import time; time.sleep(30)"], cwd=directory,
                              log_path=Path(directory) / "run.log", cancel=cancel, kill_after=5)
            self.assertIsInstance(raised.exception, processes.TimedOut)
            self.assertLess(time.monotonic() - began, 25)
            self.assertIn("was canceled", str(raised.exception))
            self.assertIn("supervise: canceled; sending SIGTERM", said.getvalue())
            # A slow stop says which stage it waited in: when the cancel was sent, SIGKILL, and the tree's end.
            log = (Path(directory) / "run.log").read_text()
            for stage in ("supervise: canceled; sending SIGTERM", "the command and its observed descendants ended at"):
                self.assertIn(stage, log)
            self.assertIn("s after the stop began", said.getvalue())
            # Negative control: a cancel never set changes nothing.
            self.assertEqual(processes.run([sys.executable, "-c", "raise SystemExit(3)"], cwd=directory,
                                           log_path=Path(directory) / "other.log", cancel=threading.Event()), 3)

    def test_a_timeout_gives_a_command_that_handles_sigterm_one_signal(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(StringIO()):
            with self.assertRaises(processes.TimedOut):
                # Stretched by load, so that the command has set its handler before the timeout comes.
                processes.supervise([sys.executable, "-c", COUNTS_TERM, directory], cwd=directory, timeout=stretched(1.5),
                                    kill_after=30)
            self.assertEqual((Path(directory) / "terms").read_text(), "TERM\n")

    def test_a_stop_reaches_descendants_in_other_sessions_then_raises_interrupted(self):
        # A task stop can deliver its SIGTERM twice, to the process group and to the process; the
        # second must not cut the command's own SIGTERM handling short with SIGKILL.
        self.addCleanup(processes._stops.clear)
        for stops in [[signal.SIGTERM], [signal.SIGTERM, signal.SIGTERM]]:
            with self.subTest(stops=len(stops)), tempfile.TemporaryDirectory() as directory:
                processes._stops.clear()
                here, real, births, begun, marks = Path(directory), processes.snapshot, {}, time.monotonic(), []
                def observed():
                    if time.monotonic() - begun > stretched(30): self.fail("supervision was still waiting after 30 s, stretched by load")
                    current = real()
                    try: root, *children = map(int, (here / "children").read_text().split())
                    except FileNotFoundError: return current
                    # ROOT waits for an adoption that never comes, so only the stop ends it.
                    if not births and all(current.get(pid, (None,))[0] == root for pid in children) \
                            and all((here / f"ready-{pid}").exists() for pid in children):
                        births.update({pid: current[pid][2] for pid in children})
                        for number in stops: processes.request_stop(number)
                    return current
                def cleanup():
                    for pid, birth in births.items():
                        if real().get(pid, (0, 0, None))[2] == birth: os.kill(pid, signal.SIGKILL)
                self.addCleanup(cleanup)
                with patch.object(processes, "snapshot", observed), contextlib.redirect_stderr(StringIO()) as error, \
                     self.assertRaises(processes.Interrupted) as raised:
                    processes.supervise([sys.executable, "-c", ROOT, directory, IGNORES_TERM, HANDLES_TERM], cwd=directory,
                                        on_stop=lambda: marks.append((here / "terminated").exists()), kill_after=0.3)
                self.assertEqual(raised.exception.signum, signal.SIGTERM)
                # on_stop ran once, before any process had the signal, and SIGTERM came first.
                self.assertEqual(marks, [False])
                self.assertTrue((here / "terminated").exists())
                current = real()
                self.assertEqual({pid for pid, birth in births.items() if current.get(pid, (0, 0, None))[2] == birth}, set())
                self.assertIn("SIGTERM received; forwarding it to the command", error.getvalue())

    def owner_never_settles(self, how, directory, kill_after, settle, waits):
        """Supervise ROOT with STUCK_OWNER, an admission owner that ignores SIGTERM and never settles, and end it
        by a stop or, with how "linger", by ROOT's exit. supervise's SETTLE_WAIT is waits; the test's is settle.

        Each sample checks the bound: once a sample returns kill_after + settle seconds after the owner's SIGTERM,
        which supervise sends after it starts timing SIGKILL, supervise must send SIGKILL before its next
        sample, however loaded the host is. Return the stderr, the owner, the moments the stop under test
        started and the owner ended, and the grace before the SIGTERM."""
        here, real, births, moments, sent, kill, linger = Path(directory), processes.snapshot, {}, {}, [], os.kill, 0.2
        # A hang's backstop only, never the bound under test: it counts from the latest progress (a file the
        # command writes, the owner seen, a signal to it) and starts after supervise's deliberate wait (#128).
        progress = {"at": time.monotonic(), "state": None, "due": False}
        def observed():
            if progress["due"] and signal.SIGKILL not in sent:
                self.fail(f"SIGKILL did not reach the owner at the first sample {kill_after:g}s + {settle:g}s "
                          "after its SIGTERM")
            state = (sorted(path.name for path in here.iterdir()), bool(births), len(sent))
            if state != progress["state"]: progress.update(at=time.monotonic(), state=state)
            if time.monotonic() - progress["at"] > (linger + kill_after + settle if births else 0) + stretched(60):
                self.fail("supervision made no progress for 60 s, stretched by load")
            current = real()
            returned = time.monotonic()
            try: root, owner = map(int, (here / "children").read_text().split())
            except FileNotFoundError: return current
            if not births and current.get(owner, (None,))[0] == root and (here / f"ready-{owner}").exists():
                births[owner] = current[owner][2]
                # A stop, or ROOT's exit once it sees its descendant adopted, starts the stop under test.
                moments["started"] = time.monotonic()
                if how == "stop": processes.request_stop(signal.SIGTERM)
                else: (here / "adopted").touch()
            alive = bool(births) and current.get(owner, (0, 0, None))[2] == births[owner]
            if births and "ended" not in moments and not alive:
                moments["ended"] = time.monotonic()
            if alive and "term" in moments and returned - moments["term"] >= kill_after + settle:
                progress["due"] = True
            return current
        def recorded(pid, number):
            # Signal 0 only asks whether the owner runs, as reading its birth does when it is first sampled
            # (processes.Sightings.note): that is no stop.
            if pid in births and number:
                if number == signal.SIGTERM: moments.setdefault("term", time.monotonic())
                sent.append(number)
            kill(pid, number)
        def cleanup():
            for pid, birth in births.items():
                if real().get(pid, (0, 0, None))[2] == birth: kill(pid, signal.SIGKILL)
        self.addCleanup(cleanup)
        with patch.object(processes, "snapshot", observed), patch.object(processes.os, "kill", recorded), \
             patch.multiple(processes, create=True, LINGER=linger, SETTLE_WAIT=waits), \
             patch.dict(os.environ, {"QUEUEKEEPER_GATE_LOCK_FILE": str(here / "gate")}), \
             contextlib.redirect_stderr(StringIO()) as error:
            command = [sys.executable, "-c", ROOT, directory, STUCK_OWNER]
            if how == "stop":
                with self.assertRaises(processes.Interrupted):
                    processes.supervise(command, cwd=directory, kill_after=kill_after)
            else:
                self.assertEqual(processes.supervise(command, cwd=directory, kill_after=kill_after), 3)
        (owner, _birth), = births.items()
        self.assertEqual(sent[:1], [signal.SIGTERM])
        self.assertIn(signal.SIGKILL, sent)
        return error.getvalue(), owner, moments, linger if how == "linger" else 0

    def test_sigkill_waits_a_bounded_time_for_an_admission_owner_that_never_settles(self):
        # An owner that never settles, as one behind a hung coordination lock would not, still ends:
        # SIGKILL reaches it SETTLE_WAIT seconds after it was due, after a stop and after the grace.
        # supervise sees the owner only at its first sample once SIGKILL is due, and waits only if that
        # comes within SETTLE_WAIT: a loaded host's samples can come seconds apart, so it is stretched.
        # Each sample checks the upper bound (owner_never_settles), not a wall-clock limit: a stall
        # that the load average did not show outlasted one on another Mac (#314).
        self.addCleanup(processes._stops.clear)
        kill_after = 0.5
        for how in ["stop", "linger"]:
            with self.subTest(how=how), tempfile.TemporaryDirectory() as directory:
                processes._stops.clear()
                settle = stretched(2)
                error, owner, moments, grace = self.owner_never_settles(how, directory, kill_after, settle, settle)
                self.assertIn(f"then SIGKILL after {kill_after:g}s", error)
                self.assertIn(f"admission owner(s) PID {owner} still running; SIGKILL waits", error)
                # A lower bound only, which a busy host cannot break.
                self.assertGreaterEqual(moments["ended"] - moments["started"], grace + kill_after + settle)
            # Negative control: a SIGKILL that waits for the owner forever fails at the first sample it was due.
            with self.subTest(how=how, waits="forever"), tempfile.TemporaryDirectory() as directory:
                processes._stops.clear()
                with self.assertRaisesRegex(AssertionError, "SIGKILL did not reach the owner at the first sample"):
                    # Fixed: the check's own bound, which no clock enforces: supervise never sends SIGKILL.
                    self.owner_never_settles(how, directory, kill_after, 0.5, float("inf"))

    def test_a_stop_leaves_an_admission_owners_new_children_to_it(self):
        # Sent the stop's SIGTERM as each appeared, three of a nested admission's ps samples in a
        # row ended, its supervision failed and its entry stayed uncertain (2026-10-27).
        self.addCleanup(processes._stops.clear)
        with tempfile.TemporaryDirectory() as directory:
            here, real, births, begun, sampled = Path(directory), processes.snapshot, {}, time.monotonic(), set()
            def observed():
                if time.monotonic() - begun > stretched(60): self.fail("supervision was still waiting after 60 s, stretched by load")
                current = real()
                try: root, *children = map(int, (here / "children").read_text().split())
                except FileNotFoundError: return current
                if not births and all(current.get(pid, (None,))[0] == root and (here / f"ready-{pid}").exists()
                                      for pid in children):
                    births.update({pid: current[pid][2] for pid in children})
                    processes.request_stop(signal.SIGTERM)
                for role in ["owner", "plain"]:
                    # A child the previous sample saw has had its signal, or been left alone.
                    sample = int((here / f"sample-{role}").read_text()) if (here / f"sample-{role}").exists() else None
                    if sample in sampled: (here / f"sampled-{role}").touch()
                    if sample in current:
                        sampled.add(sample)
                        births.setdefault(sample, current[sample][2])
                return current
            def cleanup():
                for pid, birth in births.items():
                    if real().get(pid, (0, 0, None))[2] == birth: os.kill(pid, signal.SIGKILL)
            self.addCleanup(cleanup)
            kill, sent = os.kill, []
            def recorded(pid, number):
                sent.append((pid, number))
                kill(pid, number)
            with patch.object(processes, "snapshot", observed), \
                 patch.object(processes, "SETTLE_WAIT", stretched(60), create=True), patch.object(processes.os, "kill", recorded), \
                 patch.dict(os.environ, {"QUEUEKEEPER_GATE_LOCK_FILE": str(here / "gate")}), contextlib.redirect_stderr(StringIO()):
                with self.assertRaises(processes.Interrupted):
                    processes.supervise([sys.executable, "-c", ROOT, directory, *(SAMPLES.replace("ROLE", role)
                                         for role in ["owner", "plain"])], cwd=directory, kill_after=0.5)
            owner, plain = (int((here / f"sample-{role}").read_text()) for role in ["owner", "plain"])
            self.assertIn((plain, signal.SIGTERM), sent, "a new child of another process was not sent the stop")
            self.assertNotIn((owner, signal.SIGTERM), sent, "a new child of an admission owner was sent the stop")
            self.assertIn((owner, signal.SIGKILL), sent)

    def stop_cleaning_up(self, role, root=True, strands=False, forever=False):
        """Stop CLEANS_UP, as the supervised root or below ROOT, and let its cleanup end only once SIGKILL's
        ordinary grace has passed and two more samples have seen it. Return the files it left and the stderr."""
        processes._stops.clear()
        self.addCleanup(processes._stops.clear)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        here, real, begun, seen = Path(directory.name), processes.snapshot, time.monotonic(), []
        if strands: (here / "strands").touch()
        kill_after, script = 0.3, CLEANS_UP.replace("ROLE", role)
        def observed():
            if time.monotonic() - begun > stretched(60): self.fail("supervision was still waiting after 60 s, stretched by load")
            current = real()
            if processes.requested() is None and (here / "work").exists() and list(here.glob("ready-*")) \
                    and (root or (here / "children").exists()) and int((here / "work").read_text()) in current:
                processes.request_stop(signal.SIGTERM)
            if (here / "cleanup").exists() and int((here / "cleanup").read_text()) in current:
                seen.append(time.monotonic())
                if len(seen) > 2 and seen[-1] - seen[0] > 3 * kill_after and not forever: (here / "end-cleanup").touch()
            return current
        command = [sys.executable, "-c", script, str(here)] if root else [sys.executable, "-c", ROOT, str(here), script]
        with patch.object(processes, "snapshot", observed), \
             patch.dict(os.environ, {"QUEUEKEEPER_GATE_LOCK_FILE": str(here / "gate")}), \
             contextlib.redirect_stderr(StringIO()) as error, self.assertRaises(processes.Interrupted):
            processes.supervise(command, cwd=here, kill_after=kill_after)
        registered = here / "gate.warm-push-guard.self-stopping"
        return {path.name for path in here.iterdir()}, error.getvalue(), \
            [path.name for path in registered.iterdir()] if registered.exists() else []

    def test_a_process_that_carries_out_its_own_stop_finishes_its_cleanup_past_the_ordinary_grace(self):
        # A stopped --voiceover run's own simctl and devicectl were signaled as they started, and SIGKILL followed in
        # 10 s: VoiceOver stayed on and the simulator stayed booted and reserved (vocaro/queuekeeper#545).
        for root in [True, False]:
            with self.subTest(root=root):
                left, error, registered = self.stop_cleaning_up("registers", root)
                self.assertLessEqual({"finished-work", "finished-cleanup"}, left, error)
                self.assertFalse({"signaled-work", "signaled-cleanup"} & left, error)
                self.assertIn("carries out its own stop", error)
                self.assertNotIn("sending SIGKILL", error)
                self.assertEqual(registered, [], "the registration outlived its process")

    def test_the_commands_of_a_process_that_registered_nothing_are_still_stopped_with_it(self):
        for root in [True, False]:
            with self.subTest(root=root):
                left, error, _registered = self.stop_cleaning_up("plain", root)
                self.assertIn("signaled-work", left, error)
                self.assertNotIn("finished-cleanup", left, error)
                self.assertNotIn("carries out its own stop", error)

    def test_a_command_left_by_a_process_that_carried_out_its_own_stop_is_stopped_once_it_has_ended(self):
        left, error, _registered = self.stop_cleaning_up("registers", strands=True)
        self.assertIn("signaled-work", left, error)

    def test_sigkill_ends_a_process_whose_own_stop_outlasts_its_bound(self):
        with patch.object(processes, "SELF_STOP_WAIT", 1):
            left, error, _registered = self.stop_cleaning_up("registers", forever=True)
        self.assertNotIn("finished-cleanup", left, error)
        self.assertIn("sending SIGKILL", error)

    def test_a_registration_counts_only_for_the_process_that_made_it(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(os.environ, {"QUEUEKEEPER_GATE_LOCK_FILE": str(Path(directory) / "gate")}):
            me, start = os.getpid(), resources.process_start(os.getpid())
            self.assertEqual(processes.self_stoppers({me: start}, os.environ), set())
            registered = processes.self_stop_directory(os.environ)
            registered.mkdir()
            # What a killed process left behind: no process of that PID and start runs.
            (registered / "1").write_text("Thu Jan 1 00:00:00 1970")
            with processes.self_stopping():
                self.assertEqual(processes.self_stoppers({me: start, 1: "another start"}, os.environ), {me})
                self.assertEqual(processes.self_stoppers({me: "Thu Jan  1 00:00:00 1970"}, os.environ), set())
                self.assertFalse((registered / "1").exists(), "a dead process's registration was kept")
            self.assertEqual(processes.self_stoppers({me: start}, os.environ), set())

    def test_a_registration_that_cannot_be_written_says_so_and_runs_on(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(StringIO()) as error, \
             patch.dict(os.environ, {"QUEUEKEEPER_GATE_LOCK_FILE": str(Path(directory) / "gate")}):
            processes.self_stop_directory(os.environ).write_text("in the way")
            with processes.self_stopping(): ran = True
        self.assertTrue(ran)
        self.assertIn("it could not be registered", error.getvalue())

    def orphaning(self, directory, how, **options):
        """Supervise ORPHANS, sampling only once it has orphaned its grandchild, as if that all
        happened between two samples, so that only the census can find the grandchild."""
        here, real, begun = Path(directory), processes.snapshot, time.monotonic()
        def unobserved():
            while not (here / "orphaned").exists():
                if time.monotonic() - begun > stretched(30): self.fail("the command orphaned nothing within 30 s, stretched by load")
                time.sleep(0.01)
            if how == "stays" and processes.requested() is None: processes.request_stop(signal.SIGTERM)
            return real()
        with patch.object(processes, "snapshot", unobserved), contextlib.redirect_stderr(StringIO()):
            return processes.supervise([sys.executable, "-c", ORPHANS, directory, how], cwd=directory, **options)

    def test_a_process_left_unobserved_in_the_command_session_keeps_a_failure_or_stop_uncertain(self):
        self.addCleanup(processes._stops.clear)
        for how, cause in [("exits", "exited with status 5"), ("stays", "Stopped by SIGTERM")]:
            with self.subTest(how=how), tempfile.TemporaryDirectory() as directory:
                processes._stops.clear()
                with self.assertRaisesRegex(RuntimeError, cause) as raised:
                    self.orphaning(directory, how)
                orphan = int((Path(directory) / "orphan").read_text())
                self.assertIn(f"PID {orphan} (group {orphan}, session ", str(raised.exception))
                self.assertIn("reservation retained", str(raised.exception))
                self.assertIsInstance(raised.exception, processes.Unconfirmed)
                self.assertFalse(raised.exception.timed_out)

    def test_a_timeout_whose_cleanup_finds_a_process_left_keeps_its_reservation_and_says_it_timed_out(self):
        # A gate another Mac's full swap slowed past its limit, with no test failed, was sent back as failed
        # (2026-11-15): the run is unmeasured, as a timeout is, though its reservation stays retained.
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(processes.Unconfirmed, "Timed out after") as raised:
                self.orphaning(directory, "times-out", timeout=1, kill_after=0.5)
            self.assertIn("reservation retained", str(raised.exception))
            self.assertTrue(raised.exception.timed_out)

    def test_a_failed_command_whose_orphan_has_ended_keeps_its_status(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(self.orphaning(directory, "ends"), 5)

    def test_the_census_skips_an_id_that_is_now_a_live_process_pid(self):
        # The command used session 100 and group 200. Once group 200 ended, a newcomer took PID 200
        # and its child joined its group; 300 is still in the command's session.
        listing = {200: (1, 200, "newcomer"), 201: (200, 200, "its child"), 300: (1, 300, "left behind")}
        sessions = {200: 200, 201: 200, 300: 100}
        with patch.object(processes, "snapshot", lambda: listing), patch.object(processes, "session", sessions.get):
            self.assertEqual(processes.survivors({100, 200}), [(300, 300, 100)])

    def test_the_census_skips_a_process_born_after_its_group_was_found_empty(self):
        # #240: group 200 was found without the command at closing. The kernel then gave PID 200 to a
        # launcher, which made group 200 for 201 and exited. 202 is in group 200 but was born before,
        # 203 in the same second as closing (lstart drops the fraction), 204 with a start ps printed
        # oddly: each could be the command's, so each is still found. 300 is the command's leftover
        # in session 100, which was never found empty.
        closing = time.mktime(time.strptime("Sat Nov  7 01:50:00 2026", "%a %b %d %H:%M:%S %Y")) + 0.5
        def at(seconds): return time.strftime("%a %b %e %H:%M:%S %Y", time.localtime(closing + seconds))
        listing = {201: (1, 200, at(180)), 202: (1, 200, at(-60)), 203: (1, 200, at(0)), 204: (1, 200, "soon"),
                   300: (1, 300, at(600)), 400: (1, 400, at(-600))}
        sessions = {201: 1, 202: 1, 203: 1, 204: 1, 300: 100, 400: 1}
        with patch.object(processes, "snapshot", lambda: listing), patch.object(processes, "session", sessions.get):
            self.assertEqual(processes.survivors({100, 200}, {200: closing}),
                             [(202, 200, 1), (203, 200, 1), (204, 200, 1), (300, 300, 100)])
            # With no recorded close time, every member is counted.
            self.assertEqual([pid for pid, _group, _sid in processes.survivors({100, 200})], [201, 202, 203, 204, 300])

    def test_a_failed_command_gives_the_census_when_its_group_was_found_empty(self):
        given = []
        def census(spaces, closed=None):
            given.append((set(spaces), dict(closed or {})))
            return []
        with tempfile.TemporaryDirectory() as directory, patch.object(processes, "survivors", census):
            before = time.time()
            self.assertEqual(processes.supervise([sys.executable, "-c", "raise SystemExit(5)"], cwd=directory), 5)
            after = time.time()
        [(spaces, closed)] = given
        self.assertEqual(closed.keys(), spaces)
        self.assertTrue(all(before <= moment <= after for moment in closed.values()), closed)

    def test_a_stop_before_the_command_starts_runs_nothing(self):
        self.addCleanup(processes._stops.clear)
        processes.request_stop(signal.SIGHUP)
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(processes.Interrupted, "SIGHUP before"):
                processes.supervise([sys.executable, "-c", f"open({str(Path(directory) / 'ran')!r}, 'w')"], cwd=directory)
            self.assertFalse((Path(directory) / "ran").exists())

    def test_a_stop_that_arrives_during_a_slow_listing_is_acted_on_before_the_listing_ends(self):
        # A listing of the processes stalled for most of a minute on 2026-12-17, and the SIGTERM that arrived in it was
        # acted on 27 s later (vocaro/queuekeeper#76). The listing here ends only once the command has had its SIGTERM.
        self.addCleanup(processes._stops.clear)
        processes._stops.clear()
        with tempfile.TemporaryDirectory() as directory:
            here, real, listings, outcome = Path(directory), processes.snapshot, [], {}
            command = ("import os, signal, sys, time\n"
                       "def term(*_):\n"
                       "    open(sys.argv[1] + '/terminated', 'w').write(str(time.time())); os._exit(0)\n"
                       "signal.signal(signal.SIGTERM, term)\n"
                       "open(sys.argv[1] + '/ready', 'w').close()\n"
                       "time.sleep(60)\n")
            def slow():
                current = real()
                listings.append(1)
                if len(listings) < 3 or not (here / "ready").exists(): return current
                if "stopped" not in outcome:
                    outcome["stopped"] = time.time()
                    threading.Timer(0.3, processes.request_stop, [signal.SIGTERM]).start()
                # The stalled listing: it returns once the command has had its SIGTERM, or the test's bound passes.
                deadline = time.monotonic() + stretched(20)
                while not (here / "terminated").exists() and time.monotonic() < deadline: time.sleep(0.02)
                outcome["acted"] = (here / "terminated").exists()
                return current
            with patch.object(processes, "snapshot", slow), contextlib.redirect_stderr(StringIO()) as error, \
                 self.assertRaises(processes.Interrupted):
                processes.supervise([sys.executable, "-c", command, directory], cwd=directory, kill_after=5)
            self.assertTrue(outcome.get("acted"), "the SIGTERM waited behind the listing")
            terminated = float((here / "terminated").read_text())
            self.assertLess(terminated - outcome["stopped"], stretched(5))
            self.assertIn("SIGTERM received; forwarding it to the command", error.getvalue())

    def test_a_listing_left_running_by_one_run_is_not_the_next_runs_first_listing(self):
        # supervise keeps the listing it hurried past in a dict of its own run, so that a run on the same thread
        # does not wait for it and take a listing from before it started.
        release, told, calls = threading.Event(), [], []
        def snapshot():
            calls.append(1)
            if len(calls) == 1: release.wait(stretched(20))
            return {"call": len(calls)}
        self.addCleanup(release.set)
        previous = {"before": True}
        with patch.object(processes, "snapshot", snapshot):
            ended = {}
            self.assertIs(processes.census_unless_hurried(told.append, lambda: True, previous, ended), previous)
            self.assertTrue(ended)
            # The run ended with that listing outstanding; the next run's dict is its own.
            began = time.monotonic()
            listed = processes.census_unless_hurried(told.append, lambda: False, None, {})
            self.assertEqual(listed, {"call": 2})
            self.assertLess(time.monotonic() - began, stretched(10))
            self.assertEqual(len(told), 1)


# Supervises its one command as a lane's runner does, and says nothing while it waits.
RUNNER = f"""
import os, sys
from pathlib import Path
sys.path.insert(0, {str(SOURCE)!r})
from queuekeeper import processes
here = Path(sys.argv[1])
(here / "runner").write_text(str(os.getpid()))
raise SystemExit(processes.run([sys.executable, "-c", sys.argv[2], str(here)], cwd=here, log_path=here / "inner.log"))
"""
# A command that stops before it does anything, as the test process of vocaro/queuekeeper#654 was left.
SUSPENDED = READY + ("import signal\n(here / 'work.tmp').write_text(str(os.getpid()))\n"
                     "(here / 'work.tmp').replace(here / 'work')\nos.kill(os.getpid(), signal.SIGSTOP)\n")
# A command that works for a while and prints nothing. Its CPU readings are the test's.
SILENT = READY + ("(here / 'work.tmp').write_text(str(os.getpid()))\n(here / 'work.tmp').replace(here / 'work')\n"
                  "while not (here / 'worked').exists(): time.sleep(0.05)\n")


class SupervisedStallTests(unittest.TestCase):
    """vocaro/queuekeeper#654: a runner under a lane polls the command it supervises, which is not that command's
    progress. Real processes and registration; CPU readings are the test's, a runner's 1% of a core and its
    command's none or all of one."""

    def supervised(self, here, work, *, settings, computing=False, on_sample=None):
        """Run RUNNER with work under a stall monitor; (result or error, the monitor's last record)."""
        from queuekeeper import progress
        began, seen = time.monotonic(), []
        def readings(identities, *, unavailable=None, **_options):
            if not (here / "work").exists(): return None
            elapsed, pid = time.monotonic() - began, int((here / "work").read_text())
            seen.append(None)
            # Past the bound of quiet samples, so that a monitor that counted none would have stopped it.
            if len(seen) > 6: (here / "worked").touch()
            runner = int((here / "runner").read_text())
            return {each: (start, round(.01 * elapsed, 2) if each == runner else
                           elapsed if computing and each == pid else 0) for each, start in identities.items()}
        with patch.object(progress, "cpu", side_effect=readings), contextlib.redirect_stderr(StringIO()):
            try:
                result = processes.run([sys.executable, "-c", RUNNER, str(here), work], cwd=here,
                                       log_path=here / "run.log", progress_path=here / "progress.json",
                                       stall=settings, timeout=stretched(60), kill_after=0.5)
            except (processes.Stalled, processes.TimedOut) as error:
                result = error
        return result, json.loads((here / "progress.json").read_text())

    def test_a_suspended_command_under_a_polling_runner_is_stopped_at_its_bound(self):
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory).resolve()
            result, recorded = self.supervised(here, SUSPENDED, settings={"seconds": 3, "action": "stop"})
            self.assertIsInstance(result, processes.Stalled, result)
            self.assertGreaterEqual(recorded["quietSeconds"], 3)
            runner = int((here / "runner").read_text())
            self.assertEqual([each.get("supervising") for each in recorded["processes"] if each["pid"] == runner], [1])
            self.assertEqual(processes.supervisors({runner: "Mon Jan  1 00:00:00 2000"}, os.environ), {})

    def test_a_command_that_computes_silently_under_the_same_runner_is_not_stopped(self):
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory).resolve()
            result, recorded = self.supervised(here, SILENT, settings={"seconds": 3, "action": "stop"}, computing=True)
            self.assertEqual(result, 0)
            self.assertLess(recorded["maximumQuietSeconds"], 3)
            work = int((here / "work").read_text())
            self.assertIn(work, [each["pid"] for each in recorded["lastProgress"]["processes"]])

    def test_a_registration_lasts_as_long_as_the_supervision_and_counts_each_command(self):
        identities = {os.getpid(): resources.process_start(os.getpid())}
        before = processes.supervisors(identities, os.environ).get(os.getpid(), 0)
        processes._supervising(1)
        processes._supervising(1)
        try:
            self.assertEqual(processes.supervisors(identities, os.environ), {os.getpid(): before + 2})
        finally:
            processes._supervising(-1)
            processes._supervising(-1)
        self.assertEqual(processes.supervisors(identities, os.environ).get(os.getpid(), 0), before)

    def test_the_last_registration_to_end_leaves_no_folder_and_an_earlier_one_leaves_the_others(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(processes, "_supervised", 0), \
                patch.object(processes, "supervisor_directory", return_value=Path(directory) / "supervising"):
            folder = Path(directory) / "supervising"
            processes._supervising(1)
            other = folder / str(os.getppid())
            other.write_text(" ".join(resources.process_start(os.getppid()).split()) + "\n1")
            processes._supervising(-1)
            self.assertEqual(list(folder.iterdir()), [other])
            other.unlink()
            processes._supervising(1)
            processes._supervising(-1)
            self.assertFalse(folder.exists())


class StallEvidenceTests(unittest.TestCase):
    """What a plugin saves before a stall stop is bounded and never stops the stop (vocaro/queuekeeper#654)."""

    def stalled(self, here, provider):
        from queuekeeper import plugins, progress
        with patch.object(plugins, "STALL_EVIDENCE", [provider]), \
                patch.object(progress, "cpu", side_effect=lambda ids, **_: {p: (s, 0) for p, s in ids.items()}), \
                contextlib.redirect_stderr(StringIO()):
            with self.assertRaises(processes.Stalled):
                processes.run([sys.executable, "-c", "import time; time.sleep(120)"], cwd=here,
                              log_path=here / "run.log", stall={"seconds": 1, "action": "stop"},
                              timeout=stretched(60), kill_after=0.5)
        return (here / "run.log").read_text()

    def test_the_evidence_is_saved_while_the_processes_still_run(self):
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory).resolve()
            def provider(named, folder, name):
                pid = next(iter(named))
                path = folder / f"{name}.alive"
                return [([sys.executable, "-c", "import os, sys; os.kill(int(sys.argv[1]), 0); "
                          "open(sys.argv[2], 'w').write('alive')", str(pid), str(path)], path)]
            with patch.dict(os.environ):
                os.environ.pop("QUEUEKEEPER_RESULTS_DIR", None)
                log = self.stalled(here, provider)
            self.assertEqual((here / "run.alive").read_text(), "alive")
            self.assertLess(log.index("saving evidence of the stall"), log.index("supervise: stalled:"))

    def test_a_command_that_hangs_is_killed_at_the_bound_and_a_broken_provider_is_said(self):
        def hangs(named, folder, name):
            return [([sys.executable, "-c", "import time; time.sleep(120)"], folder / "never")]
        def broken(named, folder, name): raise KeyError("broken provider")
        for provider, said in ((hangs, "saving evidence, is killed unfinished"), (broken, "broken provider"),
                               (lambda *_: [(["/no/such/program"], "x")], "evidence of the stall was not saved")):
            with self.subTest(said=said), tempfile.TemporaryDirectory() as directory, \
                    patch.object(processes, "EVIDENCE_WAIT", 0.3):
                self.assertIn(said, self.stalled(Path(directory).resolve(), provider))


    def during_evidence(self, here, command, cpu_seconds):
        """Run command under a 1 s stall bound with evidence that marks its start in here/evidence and, when command
        then prints, ends only once that is in the log. cpu_seconds(reading) is each process's CPU at that reading
        since the evidence started, 0 before. Returns (result or error, the log, the monitor's record, how often
        evidence was saved)."""
        from queuekeeper import plugins, progress
        readings, saved = [], []
        def cpu(identities, **_options):
            if (here / "evidence").exists(): readings.append(None)
            return {pid: (start, cpu_seconds(len(readings))) for pid, start in identities.items()}
        def provider(named, folder, name):
            saved.append(None)
            code = ("import sys, time\nfrom pathlib import Path\nhere = Path(sys.argv[1])\n(here / 'evidence').touch()\n"
                    "while sys.argv[2] == 'prints' and b'working' not in (here / 'run.log').read_bytes(): time.sleep(0.02)")
            return [([sys.executable, "-c", code, str(here), "prints" if "working" in command else "silent"],
                     folder / "evidence")]
        with patch.object(plugins, "STALL_EVIDENCE", [provider]), patch.object(progress, "cpu", side_effect=cpu), \
                patch.object(processes, "EVIDENCE_WAIT", stretched(30)), contextlib.redirect_stderr(StringIO()):
            try:
                result = processes.run([sys.executable, "-c", command, str(here)], cwd=here,
                                       log_path=here / "run.log", progress_path=here / "progress.json",
                                       stall={"seconds": 1, "action": "stop"}, timeout=stretched(60), kill_after=0.5)
            except (processes.Stalled, processes.TimedOut) as error:
                result = error
        return result, (here / "run.log").read_text(), json.loads((here / "progress.json").read_text()), len(saved)

    def test_a_command_that_prints_while_the_evidence_is_saved_is_not_stopped(self):
        # It ends once the monitor records that its line counted, so it never waits out another bound.
        command = READY + ("import json\nwhile not (here / 'evidence').exists(): time.sleep(0.02)\n"
                           "print('working', flush=True)\n"
                           "while not (json.loads((here / 'progress.json').read_text()).get('lastProgress') or {})"
                           ".get('log'): time.sleep(0.02)\n")
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory).resolve()
            result, log, recorded, saved = self.during_evidence(here, command, lambda _reading: 0)
            self.assertEqual(result, 0, log)
            self.assertIn("the stall stop is called off", log)
            self.assertEqual(recorded["lastProgress"]["log"], str(here / "run.log"))
            self.assertEqual(saved, 1)

    def test_a_hung_command_is_stopped_though_saving_the_evidence_costs_it_cpu(self):
        with tempfile.TemporaryDirectory() as directory:
            result, log, recorded, saved = self.during_evidence(
                Path(directory).resolve(), "import time; time.sleep(120)", lambda reading: 1 if reading else 0)
            self.assertIsInstance(result, processes.Stalled, log)
            self.assertNotIn("called off", log)
            self.assertEqual(saved, 1)

    def test_cpu_after_the_evidence_calls_off_one_stop_and_the_evidence_is_not_saved_again(self):
        with tempfile.TemporaryDirectory() as directory:
            # The second reading since the evidence started is above the first, and no later one moves.
            result, log, recorded, saved = self.during_evidence(
                Path(directory).resolve(), "import time; time.sleep(120)", lambda reading: min(reading, 2))
            self.assertIsInstance(result, processes.Stalled, log)
            self.assertLess(log.index("the stall stop is called off"), log.index("supervise: stalled:"))
            self.assertEqual(recorded["lastProgress"]["processes"][0]["change"], "cpu")
            self.assertEqual(saved, 1)


class SnapshotTests(unittest.TestCase):
    """vocaro/queuekeeper#257: supervision's samples read the kernel's process table, which ps reads, rather than
    start ps for each; recorded identities are compared with ps's text, so the rows must be its own."""

    def ps_rows(self):
        listed = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,lstart="], capture_output=True, text=True,
                                check=True, timeout=stretched(60)).stdout
        return {int(parts[0]): (int(parts[1]), int(parts[2]), parts[3])
                for parts in (line.split(maxsplit=3) for line in listed.splitlines()) if len(parts) == 4}

    def test_the_kernels_rows_are_ps_rows_byte_for_byte(self):
        with patch.dict(os.environ, {"LC_ALL": "", "LC_TIME": "", "LANG": "en_US.UTF-8"}):
            # A process that ran across both ps readings was the same process when the kernel was read between them.
            before, table, after = self.ps_rows(), processes.kernel_table(), self.ps_rows()
        self.assertIsNotNone(table)
        steady = {pid for pid in before.keys() & after.keys() if before[pid] == after[pid]}
        self.assertIn(os.getpid(), steady)
        self.assertEqual({pid: table.get(pid) for pid in steady}, {pid: before[pid] for pid in steady})
        self.assertNotIn(0, table)
        # As ps prints it, padding and all, which an identity a sample records is compared with.
        self.assertEqual(" ".join(table[os.getpid()][2].split()),
                         " ".join(subprocess.run(["ps", "-o", "lstart=", "-p", str(os.getpid())], capture_output=True,
                                                 text=True, timeout=stretched(60)).stdout.split()))

    def test_a_warm_kernel_census_uses_one_fresh_read_and_retries_a_grown_table(self):
        import ctypes
        raw = bytearray(2 * processes.KINFO_SIZE)
        for index, pid in enumerate((os.getpid(), os.getpid() + 1)):
            at = index * processes.KINFO_SIZE
            raw[at + processes.KINFO_PID:at + processes.KINFO_PID + 4] = pid.to_bytes(4, sys.byteorder)
            raw[at:at + 8] = int(time.time()).to_bytes(8, sys.byteorder)
        class Lib:
            def sysctl(self, _mib, _length, buffer, size_pointer, _new, _new_length):
                size = ctypes.cast(size_pointer, ctypes.POINTER(ctypes.c_size_t)).contents
                if buffer is None:
                    size.value = len(raw)
                    return 0
                if size.value < len(raw): return -1
                ctypes.memmove(buffer, bytes(raw), len(raw))
                size.value = len(raw)
                return 0
        with patch.dict(os.environ, {"LC_ALL": "C"}), patch.object(ctypes, "CDLL", return_value=Lib()), \
             patch.object(processes, "_kernel_capacity", 0):
            first = processes.kernel_table()
            self.assertIn(os.getpid(), first)
            self.assertEqual((processes.census_detail()["sizeCalls"], processes.census_detail()["readCalls"]), (1, 1))
            self.assertEqual(processes.kernel_table(), first)
            self.assertEqual((processes.census_detail()["sizeCalls"], processes.census_detail()["readCalls"]), (0, 1))
            processes._kernel_capacity = processes.KINFO_SIZE
            self.assertEqual(processes.kernel_table(), first)
            self.assertEqual((processes.census_detail()["sizeCalls"], processes.census_detail()["readCalls"]), (1, 2))

    def test_a_locale_whose_starts_ps_prints_otherwise_lists_by_ps(self):
        """en_GB's ps prints "Sat 28 Nov": the kernel's rows, in C's form, would match no identity ps recorded."""
        for name, value in [("LC_ALL", "en_GB.UTF-8"), ("LC_TIME", "de_DE.UTF-8"), ("LANG", "fr_FR.UTF-8")]:
            with self.subTest(name), patch.dict(os.environ, {"LC_ALL": "", "LC_TIME": "", "LANG": "", name: value}):
                self.assertIsNone(processes.kernel_table())
                with patch.object(processes.subprocess, "run", wraps=subprocess.run) as ran:
                    listing = processes.snapshot()
                self.assertEqual(ran.call_args.args[0], ["ps", "-axo", "pid=,ppid=,pgid=,lstart="])
                self.assertIn(os.getpid(), listing)
        for value in ["", "C", "POSIX", "C.UTF-8", "en_US", "en_US.UTF-8"]:
            with self.subTest(value), patch.dict(os.environ, {"LC_ALL": value, "LC_TIME": "", "LANG": ""}):
                with patch.object(processes.subprocess, "run", side_effect=AssertionError("ps started")):
                    self.assertIn(os.getpid(), processes.snapshot())

    def test_a_kernel_it_cannot_read_or_a_table_without_this_process_lists_by_ps(self):
        import ctypes
        for name, change in [("no libc", patch.object(ctypes, "CDLL", side_effect=OSError("no libc"))),
                             # Rows read at the wrong offsets name no process this one is.
                             ("misread", patch.object(processes, "KINFO_PID", processes.KINFO_PGID + 4))]:
            with self.subTest(name), patch.dict(os.environ, {"LC_ALL": "C"}), change, \
                    patch.object(processes.subprocess, "run", wraps=subprocess.run) as ran:
                self.assertIsNone(processes.kernel_table())
                self.assertIn(os.getpid(), processes.snapshot())
                self.assertEqual(ran.call_args.args[0], ["ps", "-axo", "pid=,ppid=,pgid=,lstart="])


    def test_a_timed_census_says_which_path_ran_and_splits_wall_from_cpu_and_the_call(self):
        """vocaro/queuekeeper#75: a 63 s census could not be told from scheduler delay without the split."""
        told = []
        with patch.dict(os.environ, {"LC_ALL": "C"}):
            self.assertIn(os.getpid(), processes.timed_snapshot(told.append))
        kernel = told.pop()
        self.assertEqual(kernel["path"], "kernel")
        self.assertFalse(kernel["failed"])
        self.assertGreater(kernel["processes"], 0)
        self.assertGreaterEqual(kernel["wallSeconds"], kernel["callSeconds"])
        self.assertGreaterEqual(kernel["threadCpuSeconds"], 0)
        self.assertGreaterEqual(kernel["sizeCallSeconds"], 0)
        self.assertGreaterEqual(kernel["readCallSeconds"], 0)
        self.assertGreaterEqual(kernel["callSeconds"], kernel["sizeCallSeconds"] + kernel["readCallSeconds"])
        self.assertNotIn("fallback", kernel)
        for name, value, why in [("locale", "en_GB.UTF-8", "locale"), ("unreadable", "C", "kernel-unreadable")]:
            with self.subTest(name), patch.dict(os.environ, {"LC_ALL": value}), \
                    patch.object(processes, "kernel_table", return_value=None):
                self.assertIn(os.getpid(), processes.timed_snapshot(told.append))
            ps = told.pop()
            self.assertEqual((ps["path"], ps["fallback"]), ("ps", why))
            self.assertGreaterEqual(ps["callSeconds"], 0)
            self.assertGreaterEqual(ps["kernelSeconds"], 0)
            self.assertGreaterEqual(ps["childCpuSeconds"], 0)
            self.assertGreaterEqual(ps["wallSeconds"], ps["callSeconds"])

    def test_each_thread_times_its_own_census(self):
        """Parallel lanes supervise on threads of one process: one's census detail is not another's."""
        census_detail = processes.census_detail
        census_detail().update(path="ps", fallback="locale")
        try:
            seen = []
            thread = threading.Thread(target=lambda: seen.append(dict(census_detail())))
            thread.start()
            thread.join(stretched(60))
            self.assertEqual(seen, [{}])
            self.assertEqual(census_detail()["path"], "ps")
        finally:
            census_detail().clear()

    def test_a_census_that_fails_is_still_timed(self):
        told = []
        with patch.object(processes, "snapshot", side_effect=OSError("no ps")):
            with self.assertRaises(OSError): processes.timed_snapshot(told.append)
        self.assertTrue(told[0]["failed"])

    def test_slow_census_evidence_distinguishes_pending_and_completed(self):
        with tempfile.TemporaryDirectory() as directory:
            here = Path(directory)
            release = threading.Event()
            log = processes.log_slow_census
            def record(row):
                log(row, directory=here)
                if row["state"] == "pending": release.set()
            def slow():
                release.wait(stretched(10))
                return {1: "row"}
            with patch.object(processes, "SLOW_CENSUS_SECONDS", 0), \
                 patch.object(processes, "log_slow_census", side_effect=record), \
                 patch.object(processes, "snapshot", side_effect=slow):
                self.assertEqual(processes.census_unless_hurried(lambda _: None, lambda: False, None, {}), {1: "row"})
            rows = [json.loads(line) for line in (here / "slow-census.jsonl").read_text().splitlines()]
            self.assertEqual([row["state"] for row in rows], ["pending", "completed"])
            self.assertEqual(rows[0]["thread"], rows[1]["thread"])
            self.assertEqual(rows[0]["pid"], os.getpid())
            self.assertEqual(len(rows[0]["load"]), 3)
            self.assertGreater(rows[1]["wallSeconds"], 0)


class NestedAdmissionTests(unittest.TestCase):
    """A light lane that runs qk admit itself, stopped as qk run stops it. ExampleApp's book-opening
    lane admits its own preparation (#46): a stop's SIGKILL ended its qk admit while the admitted
    command was still ending, and the entry it left refused every session's heavy work until
    attended recovery (#53)."""

    def stop(self, how, lane=True):
        """Run the resource CLI, with a guard of its own, as a light lane's command or inside the
        lane's script, and stop it once its command is ready. Returns the outcome, the supervisor's
        stderr, the directory, how the admission ended as the script saw it, and the guard's owners."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        here = Path(temporary.name)
        guard = here / "gate.warm-push-guard"
        environment = {name: value for name, value in os.environ.items() if name != "QUEUEKEEPER_RESOURCE_TOKEN"}
        environment.update(PYTHONPATH=str(SOURCE), HEAVY_SLOT_DIR=str(here / "slots"), QUEUEKEEPER_GATE_LOCK_FILE=str(here / "gate"))
        nested = [sys.executable, "-c", SLOW_TO_END, str(here), how]
        admission = ([sys.executable, "-m", "queuekeeper.resources", "--", *nested] if how == "ends"
                     else [sys.executable, "-c", UNOBSERVING, str(here), "--", *nested])
        command = [sys.executable, "-c", LANE, str(here), *admission] if lane else admission
        real, begun, births, roles, error = processes.snapshot, time.monotonic(), {}, {}, StringIO()
        def running(role, current):
            return roles.get(role) in births and current.get(roles[role], (0, 0, None))[2] == births[roles[role]]
        def observed():
            # The first sample waits for the command, after any descendant it leaves.
            while not (here / "command").exists():
                if time.monotonic() - begun > stretched(60): self.fail("the admitted command was not ready within 60 s, stretched by load")
                time.sleep(0.01)
            if time.monotonic() - begun > stretched(120): self.fail("supervision was still waiting after 120 s, stretched by load")
            current = real()
            if not births:
                owner = next(iter(json.loads(guard.read_text())["owners"].values()))["pid"]
                roles.update(command=int((here / "command").read_text()), admission=owner)
                if lane and owner in current: roles["script"] = current[owner][0]
                if (here / "orphan").exists(): roles["orphan"] = int((here / "orphan").read_text())
                births.update({pid: current[pid][2] for pid in roles.values() if pid in current})
                processes.request_stop(signal.SIGTERM)
            # The command ends only once this supervisor's SIGKILL is due and waits for the admission.
            waiting = "SIGKILL waits" in error.getvalue()
            if waiting: (here / "due").touch()
            # Once the admission it waits for has ended, the script records how before this
            # supervisor sees it gone and sends SIGKILL to what remains, the script included.
            while waiting and running("script", current) and not running("admission", current) \
                    and not (here / "status").exists():
                if time.monotonic() - begun > stretched(120): self.fail("the lane's script recorded nothing within 120 s, stretched by load")
                time.sleep(0.01)
                current = real()
            return current
        def cleanup():
            for pid, birth in births.items():
                if real().get(pid, (0, 0, None))[2] == birth: os.kill(pid, signal.SIGKILL)
        self.addCleanup(cleanup)
        processes._stops.clear()
        self.addCleanup(processes._stops.clear)
        # This supervisor's KILL_AFTER is shorter than the admitted command takes to end, and than
        # the nested admission's own. SETTLE_WAIT is long, so that a busy host cannot reach it.
        with patch.object(processes, "snapshot", observed), \
             patch.object(processes, "SETTLE_WAIT", stretched(300), create=True), contextlib.redirect_stderr(error):
            try: outcome = processes.run(command, cwd=here, log_path=here / "lane.log", env=environment, kill_after=1)
            except (processes.Interrupted, RuntimeError) as raised: outcome = raised
        status = (here / "status").read_text() if (here / "status").exists() else None
        owners = json.loads(guard.read_text())["owners"] if guard.exists() else {}
        return outcome, error.getvalue(), here, status, owners

    def test_a_stopped_lane_lets_its_nested_admission_settle_before_sigkill_and_leaves_no_entry(self):
        for lane in [True, False]:
            with self.subTest(lane=lane):
                outcome, error, here, status, owners = self.stop("ends", lane)
                log = (here / "lane.log").read_text()
                self.assertEqual(owners, {}, f"{error}\n{log}")
                self.assertIsInstance(outcome, processes.Interrupted, f"{error}\n{log}")
                self.assertTrue((here / "terminated").exists())
                if lane:
                    # The admission ended by the stop it carried out, not by SIGKILL.
                    self.assertEqual(status, str(-signal.SIGTERM), f"{error}\n{log}")

    def test_a_nested_admission_whose_command_leaves_a_descendant_still_leaves_its_entry_uncertain(self):
        outcome, error, here, status, owners = self.stop("leaves")
        log = (here / "lane.log").read_text()
        orphan = int((here / "orphan").read_text())
        # The admission settled its entry itself, as uncertain, once its census found the descendant.
        self.assertEqual(status, str(-signal.SIGTERM), f"{error}\n{log}")
        self.assertEqual([owner.get("uncertain") for owner in owners.values()], [True], f"{error}\n{log}")
        self.assertIsInstance(outcome, RuntimeError)
        self.assertIn(f"PID {orphan} (group {orphan}, session ", str(outcome))
        self.assertIn("reservation retained", str(outcome))


# Prints the inode open at descriptor argv[1], or "closed".
DESCRIPTOR = """
import os, sys
try: print("open", os.fstat(int(sys.argv[1])).st_ino)
except OSError: print("closed")
"""
# Validates the inherited admission, then runs a command that validates it again: nested work two deep.
REUSES = """
import sys
from pathlib import Path
from queuekeeper import processes, resources
print("child", resources.inherited(), flush=True)
log = Path(sys.argv[1]) / "grandchild.log"
status = processes.run([sys.executable, "-c", "from queuekeeper import resources; print('grandchild', resources.inherited())"],
                       cwd=sys.argv[1], log_path=log)
print(log.read_text(), end="")
raise SystemExit(status)
"""


def is_open(fd):
    try: os.fstat(fd)
    except OSError: return False
    return True


class InheritedDescriptorTests(unittest.TestCase):
    """A command inherits the admission lock descriptors that the token names only while this process
    holds them. qk unittest under qk admit started each module's process with the token and without
    its descriptor, and a lane group's lane in one failed to start with EBADF (#70)."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.here = Path(temporary.name)
        # The caller's own token is restored afterward.
        variables = patch.dict(os.environ, {"PYTHONPATH": str(SOURCE), "HEAVY_SLOT_DIR": str(self.here / "slots"),
                                            "QUEUEKEEPER_GATE_LOCK_FILE": str(self.here / "gate")})
        variables.start()
        self.addCleanup(variables.stop)
        os.environ.pop(resources.TOKEN, None)

    def run_with(self, token, *command):
        """Run a Python command under this token, as a lane runs, and return its status and output."""
        log = self.here / "command.log"
        status = processes.run([sys.executable, "-c", *command], cwd=self.here, log_path=log,
                               env={**os.environ, resources.TOKEN: token})
        return status, log.read_text()

    def test_a_command_inherits_an_admissions_descriptors_and_reuses_it_two_deep(self):
        with contextlib.redirect_stderr(StringIO()), resources.Admission("outer", timeout=0):
            token = os.environ[resources.TOKEN]
            self.assertEqual(self.run_with(token, REUSES, str(self.here)), (0, "child True\ngrandchild True\n"))
            # The descriptor reaches the command as the lock file itself.
            (item,) = json.loads(token)["locks"]
            self.assertEqual(self.run_with(token, DESCRIPTOR, str(item["fd"])),
                             (0, f"open {os.stat(item['path']).st_ino}\n"))

    def test_a_descriptor_this_process_does_not_hold_as_the_tokens_lock_is_not_passed(self):
        # A number nothing here holds, above the descriptors Popen's own pipes take.
        number = next(fd for fd in range(200, 1000) if not is_open(fd))
        lock, unrelated = self.here / "lock", self.here / "unrelated"
        lock.write_text(f"{os.getpid()} forged label\n")
        unrelated.write_text("not a lock\n")
        token = lambda nonce="forged": json.dumps({"schemaVersion": 1, "exclusive": False, "model": False,
            "guard": str(self.here / "gate.warm-push-guard"), "locks": [{"fd": number, "path": str(lock), "nonce": nonce}]})
        # Closed here, as the token's descriptor was in each module's process qk unittest started:
        # passing it stopped the command from starting with EBADF. A token that is not JSON names
        # nothing to pass.
        for case, value in {"closed": token(), "not JSON": "{"}.items():
            with self.subTest(case):
                self.assertEqual(self.run_with(value, DESCRIPTOR, str(number)), (0, "closed\n"))
        # Open on another file, or on the lock without the token's owner in it: passing it gave the
        # command that file. The positive control: open on the lock that names the owner, it is passed.
        cases = [("another file", unrelated, "forged", "closed"), ("another owner", lock, "another", "closed"),
                 ("the owner's lock", lock, "forged", f"open {os.stat(lock).st_ino}")]
        for case, path, nonce, expected in cases:
            with self.subTest(case):
                fd = os.open(path, os.O_RDWR)
                try:
                    os.dup2(fd, number)
                    result = self.run_with(token(nonce), DESCRIPTOR, str(number))
                finally:
                    os.close(fd)
                    os.close(number)
                self.assertEqual(result, (0, f"{expected}\n"))
