"""RemoteRecoveryTests, one of the integration.test_remote modules (vocaro/queuekeeper#631). A run whose connection,
dispatcher or host process ends early: what stops it and what is collected."""
import contextlib
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import farm, lane_results, merge_queue, offload_host, processes, remote, resources
from queuekeeper_mobile import devices
from queuekeeper import waiting
import host_isolation
from test_support import apple_host
from host_isolation import stretched
from test_support.remote_farm import RemoteCase, commit_all, git, without_toolkit

# Shard these individually, as the fake-farm dispatch tests of test_remote are: together their real Queuekeeper runs
# can bound the suite.
shard_by = "test"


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


class RemoteRecoveryTests(RemoteCase):
    """A run whose connection, dispatcher or host process ends early: what stops it and what is collected."""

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

    def test_sigterm_to_the_supervisor_of_a_remote_unittest_lane_is_unmeasured(self):
        settings = self.project / "queuekeeper.json"
        project = json.loads(settings.read_text())
        project["lanes"]["resident"]["command"] = ["qk", "unittest", "-s", "pkg", "--jobs", "1"]
        settings.write_text(json.dumps(project))
        (self.project / "pkg/test_a.py").write_text(
            "import unittest\nclass Finished(unittest.TestCase):\n    def test_one(self): pass\n")
        # resident() reads the PID of the lane command, here the parent of this test's shard.
        (self.project / "pkg/test_b.py").write_text(
            "import os, pathlib, time, unittest\nclass Waiting(unittest.TestCase):\n"
            "    def test_two(self):\n"
            "        pathlib.Path('.build/resident.pid').write_text(str(os.getppid()))\n"
            "        time.sleep(120)\n")
        self.commit = commit_all(self.project)
        with self.resident(kill=False) as (lane, dispatcher):
            supervisor = subprocess.check_output(["ps", "-o", "ppid=", "-p", str(lane)], text=True)
            os.kill(int(supervisor), signal.SIGTERM)
            output = dispatcher.communicate(timeout=stretched(60))[0].decode()
            self.assertEqual(dispatcher.returncode, lane_results.UNMEASURED, output)
            directory = self.project / ".build/queuekeeper/remote/resident"
            result = json.loads((directory / "source.json").read_text())["result"]
            self.assertFalse(result["stopped"])
            self.assertEqual(result["exitStatus"], -signal.SIGTERM)
            self.assertIn("Not reached or not finished, 1 of 2 tests", (directory / "run.log").read_text())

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

    def outlasting(self, lane):
        """Run lane, whose connection is lost once it has started, and return its status, output and error, and how
        many connections collected it."""
        marker = self.checkout(0) / ".build/outlast.pid"
        connections = Path(self.temp.name) / "connections"
        with self.dropping(marker, FAKE_CONNECTIONS=str(connections)):
            status, output, error = self.qk("remote", "run", lane)
        return status, output, error, len(connections.read_text().splitlines()) if connections.exists() else 0

    def disconnected_gate(self, misses, *, queue_gate=True, pause=True, resume=False):
        """Drop a running gate. Each entry in misses fails one reconnect and gives the TCP probe's
        failure (None for a port that answers). The next connection can collect the real journal."""
        settings = self.project / "queuekeeper.json"
        project = json.loads(settings.read_text())
        project["lanes"]["gate"]["command"] = project["lanes"]["outlast"]["command"]
        settings.write_text(json.dumps(project))
        commit_all(self.project)
        marker = self.checkout(0) / ".build/outlast.pid"
        connections = Path(self.temp.name) / "connections"
        rewind, reach = remote.Frames.rewind, remote.reach
        attempts = 0

        def reconnect(frames):
            nonlocal attempts
            attempts += 1
            if attempts == 1 and pause: farm.pause("fake", "going away")
            if attempts <= len(misses):
                os.environ["FAKE_SSH_SAYS"] = "ssh: connect to host fake port 22: Host is down"
            else:
                os.environ.pop("FAKE_SSH_SAYS", None)
            rewind(frames)

        def probe(*args):
            if 0 < attempts <= len(misses):
                if resume and attempts == len(misses): farm.resume("fake")
                return 0.1, misses[attempts - 1]
            return reach(*args)

        with self.dropping(marker, FAKE_CONNECTIONS=str(connections)), \
                patch.object(remote.Frames, "rewind", reconnect), patch.object(remote, "reach", probe), \
                patch.object(remote, "local_network_lost", return_value=None), patch.object(remote, "REATTACH_PAUSE", 0.1):
            if queue_gate: os.environ[remote.QUEUE_GATE] = "1"
            status, output, error = self.run_here("--offload-only", "gate")
        self.assertTrue(connections.exists(), output + error)
        return status, output + error, len(connections.read_text().splitlines())

    def test_a_queue_gate_gives_up_early_when_a_paused_mac_stays_out_of_reach(self):
        status, log, attempts = self.disconnected_gate(["Host is down", "No route to host", "no answer in 1 s"])
        self.assertEqual(status, lane_results.UNMEASURED, log)
        self.assertEqual(attempts, 3)
        self.assertIn("fake is paused and its ssh port did not answer 3 consecutive reconnects", log)
        self.assertIn("Its status on fake is unknown", log)
        self.assertIn("Look for its journal", log)
        self.assertFalse((self.project / ".build/queuekeeper/remote/gate/source.json").exists())
        self.assertTrue(self.journals())

    def test_an_answer_between_misses_keeps_a_paused_macs_gate_collectible(self):
        status, log, attempts = self.disconnected_gate(["Host is down"] * 2 + [None] + ["Host is down"] * 2)
        self.assertEqual(status, 0, log)
        self.assertEqual(attempts, 6)

    def test_a_queue_gate_keeps_trying_a_mac_in_service(self):
        status, log, attempts = self.disconnected_gate(["Host is down"] * 3, pause=False)
        self.assertEqual(status, 0, log)
        self.assertEqual(attempts, 4)

    def test_resuming_during_the_last_probe_keeps_the_gate_collectible(self):
        status, log, attempts = self.disconnected_gate(["Host is down"] * 3, resume=True)
        self.assertEqual(status, 0, log)
        self.assertEqual(attempts, 4)
        self.assertNotIn("fake", farm.resting())

    def test_a_manual_gate_keeps_trying_a_paused_mac(self):
        status, log, attempts = self.disconnected_gate(["Host is down"] * 3, queue_gate=False)
        self.assertEqual(status, 0, log)
        self.assertEqual(attempts, 4)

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
        self.assertNotIn(remote.HOST_STARTED, output + error + log + (results / "output.log").read_text())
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
            self.assertIn("The run is unmeasured, and it has ended on fake.", error)
            # Only to hear that the run has ended: its result is not collected.
            self.assertNotIn("Reconnecting to collect", error)
            entry = devices.Record(self.record_here).entry("iPhone")
            self.assertEqual((entry["state"], entry["activeRun"], entry.get("uncertain")), ("reserved", False, None))
            self.all_ended(lane, self.runner())
            self.assertEqual(self.journals(), [])
        finally:
            self.reap(lane)

    def lose_a_leased_run(self, answers, wait):
        """Lose the connection of a run on a device, with answers for what the farm Mac says of its end and wait for how
        long it is asked. Returns the device's entry, whether it was active at each question, and what was said."""
        marker, record = self.checkout(0) / ".build/leased.pid", devices.Record(self.record_here)
        command = ("import os, pathlib, time; pathlib.Path('.build').mkdir(exist_ok=True); "
                   "part = pathlib.Path('.build/leased.part'); part.write_text(str(os.getpid())); "
                   "part.rename('.build/leased.pid'); time.sleep(600)")
        left, seen, lane = list(answers), [], None
        def ask(_asked, _source):
            seen.append(record.entry("iPhone")["activeRun"])
            return left.pop(0)
        self.hold()
        try:
            with self.dropping(marker), patch.object(remote, "ask_stop", ask), \
                    patch.object(remote, "REATTACH_PAUSE", 0), patch.object(remote, "DEVICES_WAIT", wait):
                status, output, error = self.qk("remote", "admit", "--device", "iPhone", "--device-owner", "session-a",
                                                 "--", sys.executable, "-c", command)
            lane = int(marker.read_text())
            self.assertEqual(status, lane_results.UNMEASURED, output + error)
            self.all_ended(lane, self.runner())
            return record.entry("iPhone"), seen, error
        finally:
            self.reap(lane)

    def test_a_device_stays_in_use_until_the_farm_mac_says_that_its_lost_run_has_ended(self):
        # vocaro/queuekeeper#740: the farm Mac may still be stopping the run when the connection is lost here.
        entry, seen, _ = self.lose_a_leased_run(["stopping", None, "ended"], stretched(600))
        self.assertEqual(seen, [True, True, True])
        self.assertEqual((entry["activeRun"], entry.get("uncertain")), (False, None))

    def test_a_device_whose_lost_run_cannot_be_asked_about_is_left_uncertain(self):
        entry, seen, error = self.lose_a_leased_run([None], 0)
        self.assertEqual(seen, [True])
        self.assertEqual((entry["activeRun"], entry.get("uncertain")), (True, True))
        self.assertIn("`qk devices recover` frees them", error)

    @without_toolkit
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

    @without_toolkit
    def test_a_lane_that_ignores_the_stop_at_its_bound_is_killed(self):
        self.ignoring_a_stop(offload_host._overran.set)

    @without_toolkit
    def test_a_lane_that_ignores_a_stop_once_its_connection_ended_is_killed(self):
        # As when its dispatcher died and the watcher asked for the stop (vocaro/queuekeeper#723).
        with patch.object(offload_host, "_detached_at", None):
            self.ignoring_a_stop(lambda: setattr(offload_host, "_detached_at", time.monotonic()))

    def ignoring_a_stop(self, unattended):
        """Stop a step whose command ignores SIGTERM, after unattended() says that nobody waits for it."""
        self.addCleanup(offload_host._stop.clear)
        self.addCleanup(offload_host._overran.clear)
        directory = Path(self.temp.name)
        ready = directory / "ignoring"
        child = ("import pathlib, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                 f"pathlib.Path({str(ready)!r}).touch(); time.sleep(600)")
        def stop():
            deadline = time.monotonic() + stretched(60)
            while not ready.exists() and time.monotonic() < deadline: time.sleep(0.02)
            unattended()
            offload_host._stop.set()
        thread = threading.Thread(target=stop)
        thread.start()
        lock = os.open(directory / "slot.lock", os.O_CREAT | os.O_RDWR)
        self.addCleanup(os.close, lock)
        with patch.object(offload_host, "emit"), patch.object(offload_host, "OVERRUN_KILL_SECONDS", 0.2):
            status = offload_host.step([sys.executable, "-c", child], directory, dict(os.environ), lock, None)
        thread.join()
        self.assertEqual(status, -signal.SIGKILL)

    def stepped(self, child):
        """Run the Python program child as a step of offload_host.py's, and return its status and its process."""
        started, popen = [], subprocess.Popen
        class Recorded(popen):
            def __init__(self, *arguments, **options):
                super().__init__(*arguments, **options)
                started.append(self)
        directory = Path(self.temp.name)
        lock = os.open(directory / "slot.lock", os.O_CREAT | os.O_RDWR)
        self.addCleanup(os.close, lock)
        with patch.object(offload_host, "emit"), patch.object(offload_host.subprocess, "Popen", Recorded):
            status = offload_host.step([sys.executable, "-c", child], directory, dict(os.environ), lock, None)
        return status, started[0]

    @without_toolkit
    def test_a_step_closes_its_commands_pipes_once_its_relays_end(self):
        status, child = self.stepped("print('done')")
        self.assertEqual((status, child.stdout.closed, child.stderr.closed), (0, True, True))

    @without_toolkit
    def test_a_step_does_not_wait_for_a_survivor_that_holds_its_commands_pipes(self):
        release = Path(self.temp.name) / "release"
        survivor = (f"import pathlib, time; deadline = time.monotonic() + {stretched(120)}\n"
                    f"while not pathlib.Path({str(release)!r}).exists() and time.monotonic() < deadline: time.sleep(0.02)")
        try:
            with patch.object(offload_host, "DRAIN_SECONDS", 0.1):
                status, child = self.stepped(
                    f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {survivor!r}])")
            # Returned while the survivor holds both pipes, which are still being read, so neither is closed yet.
            self.assertEqual((status, child.stdout.closed, child.stderr.closed), (0, False, False))
        finally:
            release.touch()
        self.assertTrue(waiting.wait_until(lambda: child.stdout.closed and child.stderr.closed,
                                           stall=stretched(30), interval=0.02))

    @contextlib.contextmanager
    def connections_carried(self):
        """Each connection to another Mac that a dispatch starts to carry a run, its standard error in its output."""
        carried, popen = [], subprocess.Popen
        class Recorded(popen):
            def __init__(self, command, *arguments, **options):
                super().__init__(command, *arguments, **options)
                if options.get("stderr") == subprocess.STDOUT and list(command[:len(remote.SSH)]) == list(remote.SSH):
                    carried.append(self)
        with patch.object(remote.subprocess, "Popen", Recorded):
            yield carried

    def assert_closed(self, carried, at_least=1):
        self.assertGreaterEqual(len(carried), at_least)
        for channel in carried:
            self.assertEqual((channel.returncode is not None, channel.stdin.closed, channel.stdout.closed),
                             (True, True, True), channel.args[:2])

    def test_a_dispatch_closes_its_connections_pipes(self):
        with self.connections_carried() as carried:
            status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assert_closed(carried)

    def test_a_dispatch_closes_the_pipes_of_a_lost_connection_and_of_its_reconnection(self):
        with self.connections_carried() as carried:
            status, output, error, _ = self.outlasting("outlast")
        self.assertEqual(status, 0, output + error)
        self.assert_closed(carried, at_least=2)

    def test_a_stopped_dispatch_closes_its_connections_pipes(self):
        running = self.checkout(0) / ".build/slow.pid"
        asked = lambda: signal.SIGTERM if running.exists() else None
        with self.connections_carried() as carried, patch.object(remote.processes, "requested", asked):
            status, output, error = self.qk("remote", "run", "slow")
        self.assertNotEqual(status, 0, output + error)
        self.assertIn("stop requested", error)
        self.assert_closed(carried)

    def test_a_dispatch_that_raises_ends_its_connection_and_closes_its_pipes(self):
        take = remote.Frames.take
        def fail(frames, line):
            # At the run's result, so that nothing is left running on the other Mac.
            if take(frames, line) == b"R ": raise RuntimeError("the log could not be kept")
        with self.connections_carried() as carried, patch.object(remote.Frames, "take", fail):
            with contextlib.suppress(RuntimeError): self.qk("remote", "run", "check")
        self.assert_closed(carried)

    @without_toolkit
    def test_a_connections_output_still_being_read_is_not_closed_under_its_reader(self):
        # ssh can leave a child of its own holding the pipe, as a ProxyCommand does.
        channel = subprocess.Popen(["/bin/sh", "-c", "sleep 300 & echo $!; wait"], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE)
        holder = int(channel.stdout.readline())
        def read():
            with channel.stdout:
                for _ in iter(channel.stdout.readline, b""): pass
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        try:
            with patch.object(offload_host, "DRAIN_SECONDS", 0.1): remote.disconnect(channel, reader)
            self.assertEqual((channel.returncode is not None, channel.stdin.closed, channel.stdout.closed),
                             (True, True, False))
        finally:
            os.kill(holder, signal.SIGKILL)
        reader.join(stretched(30))
        self.assertTrue(channel.stdout.closed)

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

    @contextlib.contextmanager
    def resident(self, kill=True):
        """A resident lane running on another Mac under a dispatcher in a process of its own, killed with its
        watcher unless kill is false, and the lane's PID."""
        marker = self.checkout(0) / ".build/resident.pid"
        dispatcher = subprocess.Popen([sys.executable, str(self.toolkit / "bin/qk"), "--project", str(self.project),
                                       "remote", "run", "resident"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        lane = None
        try:
            lane = self.read_pid(marker, dispatcher)
            self.assertEqual(len(self.records()), 1)
            self.assertTrue(Path(os.environ["FAKE_GATE"] + ".warm-push-guard").exists(), "the run took no admission")
            if kill:
                # Its watcher too, as a restart of this Mac ends both, which leaves the run to what comes later.
                self.reap(*self.watchers())
                dispatcher.kill()
                dispatcher.communicate(timeout=stretched(60))
            yield lane, dispatcher
        finally:
            self.reap(lane)
            if dispatcher.poll() is None: dispatcher.kill()
            dispatcher.communicate()
            if lane is not None: self.all_ended(self.runner())

    def sender_tree(self, dispatcher):
        """The PIDs of dispatcher and of every process descended from it on this Mac, as its parent PIDs say now:
        what a connection's stand-in for ssh (DROPPER) started belongs to another Mac, and is left out."""
        listed = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,args="], capture_output=True, text=True, check=True)
        rows = [line.split(None, 2) for line in listed.stdout.splitlines()]
        found, look = [], [dispatcher.pid]
        while look:
            pid = look.pop()
            found.append(pid)
            command = next((row[2] for row in rows if int(row[0]) == pid and len(row) > 2), "")
            if "drop.py" not in command: look += [int(row[0]) for row in rows if int(row[1]) == pid]
        return found

    def stop_task(self, dispatcher):
        """Stop dispatcher as Claude Code stops a task: SIGTERM to every process descended from its shell, ssh among
        them, then SIGKILL 1.5 s later (vocaro/queuekeeper#723)."""
        for number in (signal.SIGTERM, signal.SIGKILL):
            for pid in self.sender_tree(dispatcher):
                with contextlib.suppress(ProcessLookupError): os.kill(pid, number)
            if number == signal.SIGTERM: time.sleep(1.5)
        return dispatcher.communicate(timeout=stretched(60))[0].decode()

    def watchers(self):
        """The PIDs of the watchers of this test's dispatches (remote.watch_dispatcher), which name their records."""
        listed = subprocess.run(["ps", "-axww", "-o", "pid=,args="], capture_output=True, text=True, check=True).stdout
        return [int(line.split(None, 1)[0]) for line in listed.splitlines()
                if "remote.stop_when_dead" in line and str(remote.dispatch_records()) in line]

    def test_a_sender_killed_soon_after_its_stop_still_stops_the_farm_mac_run(self):
        # ssh ends with the SIGTERM, so only another connection can carry the stop, and the sender is killed before
        # that one is made. No later dispatch or worker is there to find it dead.
        with self.dropping(self.project / "never", FAKE_RECONNECT_SECONDS="5"), \
                self.resident(kill=False) as (lane, dispatcher):
            output = self.stop_task(dispatcher)
            self.assertEqual(dispatcher.returncode, -signal.SIGKILL, output)
            self.assert_stopped_and_slot_free(lane)
            self.until(lambda: not self.records() and not self.watchers(), "the watcher ended")

    def test_a_watcher_goes_on_until_the_farm_mac_can_be_reached(self):
        away = Path(self.temp.name) / "away"
        ssh = self.tools / "ssh"
        real = ssh.rename(self.tools / "ssh-there")
        ssh.write_text(f'#!/bin/sh\n[ -e {shlex.quote(str(away))} ] && echo asked >> {shlex.quote(str(away))} && exit 255\n'
                       f'exec {shlex.quote(str(real))} "$@"\n')
        host_isolation.executable(ssh)
        with self.dropping(self.project / "never"), self.resident(kill=False) as (lane, dispatcher):
            away.touch()
            dispatcher.kill()
            dispatcher.communicate(timeout=stretched(60))
            self.until(lambda: away.read_text().count("asked") >= 2, "the watcher tried again")
            os.kill(lane, 0)
            self.assertEqual(len(self.records()), 1)
            away.unlink()
            self.assert_stopped_and_slot_free(lane)
            self.until(lambda: not self.records() and not self.watchers(), "the watcher ended")

    def test_a_watcher_leaves_the_run_of_a_sleeping_sender_alone(self):
        # A Mac that sleeps stops its processes where they are, and its connection drops: the run goes on.
        with self.dropping(self.project / "never"), self.resident(kill=False) as (lane, dispatcher):
            connection = [pid for pid in self.sender_tree(dispatcher) if pid != dispatcher.pid]
            os.kill(dispatcher.pid, signal.SIGSTOP)
            for pid in connection: os.kill(pid, signal.SIGKILL)
            time.sleep(stretched(3))
            os.kill(lane, 0)
            self.assertEqual((len(self.records()), len(self.watchers())), (1, 1))

    def test_a_dispatch_that_ends_by_itself_leaves_no_watcher(self):
        started, watch = [], remote.watch_dispatcher
        def counted(*arguments):
            started.append(arguments)
            return watch(*arguments)
        with patch.object(remote, "watch_dispatcher", counted):
            status, output, error = self.qk("remote", "run", "check")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(len(started), 1)
        self.until(lambda: not self.watchers(), "the watcher ended")

    @without_toolkit
    def test_a_watcher_that_cannot_start_is_said_and_stops_no_dispatch(self):
        with patch.object(remote.subprocess, "run", side_effect=OSError("no more processes")), \
                contextlib.redirect_stderr(StringIO()) as error:
            self.assertIsNone(remote.watch_dispatcher(Path("/record.json"), 60))
        self.assertIn("nothing watches this dispatch", error.getvalue())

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

    @without_toolkit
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


if __name__ == "__main__":
    unittest.main()
