"""When admission keeps or releases a guard entry and which owners it trusts."""
import contextlib
from io import StringIO
import json
import os
import re
from pathlib import Path
import signal
import subprocess
import sys
import time
from unittest.mock import patch

import host_isolation
from host_isolation import stretched
from queuekeeper import cli, lane_results, processes, resources
from test_support.admission import AdmissionCase, malformed_guards


class GuardTests(AdmissionCase):
    def test_an_unreadable_unknown_or_uncertain_guard_is_never_reclaimed(self):
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        # Whatever wrote a guard admission cannot read may still run what it records, so admission waits and
        # leaves its bytes as they are: a torn write, JSON that is no guard, another version's, another program's
        # such as an older push keeper's, and owners without admission's marker.
        for text in ['{"vocaroEngineering": 1, "owners": {', "[]", '{"vocaroEngineering": 2, "owners": {}}',
                     '{"keeper": 123456, "checkoutLock": "/tmp/lock"}', '{"owners": {}}']:
            with self.subTest(text):
                guard.write_text(text)
                with contextlib.redirect_stderr(StringIO()), self.assertRaisesRegex(TimeoutError, re.escape(
                        f"the guard {guard} is unreadable or not in admission's format and requires inspection")):
                    with resources.Admission("blocked", timeout=0): self.fail("admitted")
                self.assertEqual(guard.read_text(), text)
        guard.unlink()
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            with resources.Admission("owned", timeout=0): raise RuntimeError("uncertain")
        self.assertTrue(guard.exists())
        # The uncertain entry is counted as the slot it held (#89): exclusive work waits behind it, and work within
        # the free slots goes on beside it.
        with contextlib.redirect_stderr(StringIO()), self.assertRaisesRegex(TimeoutError, "is counted as slot 0"):
            with resources.Admission("blocked", exclusive=True, timeout=0): pass
        with contextlib.redirect_stderr(StringIO()), resources.Admission("beside", timeout=0) as beside:
            self.assertEqual([slot for slot, _fd in beside.descriptors], [1])
        self.assertTrue(json.loads(guard.read_text())["owners"])

    def test_a_guard_whose_owners_are_not_entries_in_admissions_format_is_refused_and_left_byte_for_byte(self):
        # Such a guard made admission raise AttributeError or KeyError, or admit work beside an entry it could not
        # read, where it refuses a guard it cannot parse (#72). Each attempt, nested work and a job's own stop or
        # end now treat it alike, and leave its bytes as they are.
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        refused = f"the guard {guard} is unreadable or not in admission's format"
        waiting = f"({refused} and requires inspection; `python3 scripts/qk admissions recover` lists it); no lock was reclaimed"
        with contextlib.redirect_stderr(StringIO()), resources.Admission("held", timeout=0) as held:
            written = guard.read_text()
            entry = json.loads(written)["owners"][held.identity]
            # The entry admission writes, which each case changes.
            self.assertEqual(set(entry) - {"asleep"}, {"pid", "start", "born", "label", "exclusive", "model", "admitted",
                                                     "origin", "directory", "foreground"})
            # The positive controls, first, so that no case before them can hold a slot: the guard as admission
            # wrote it, beside an older toolkit's entry, which has no model or admission time, or with a field a
            # newer toolkit may add, admits work beside it and nested work.
            older = {field: entry[field] for field in ["pid", "start", "label", "exclusive"]}
            for name, text in [("as admission wrote it", written),
                               ("beside an older toolkit's entry",
                                json.dumps({"vocaroEngineering": 1, "owners": {held.identity: entry, "older": older}})),
                               ("with a field a newer toolkit may add",
                                json.dumps({"vocaroEngineering": 1, "owners": {held.identity: {**entry, "newer": [1]}}}))]:
                with self.subTest(name):
                    guard.write_text(text)
                    with patch.dict(os.environ):
                        os.environ.pop(resources.TOKEN)
                        with resources.Admission("beside", timeout=0) as beside:
                            self.assertEqual(set(json.loads(guard.read_text())["owners"]),
                                             {*json.loads(text)["owners"], beside.identity})
                    self.assertEqual(json.loads(guard.read_text()), json.loads(text))
                    with resources.Admission("nested", timeout=0) as nested: self.assertTrue(nested.reused)
            for name, text in malformed_guards(held.identity, entry).items():
                with self.subTest(name):
                    guard.write_text(text)
                    with patch.dict(os.environ):
                        os.environ.pop(resources.TOKEN)
                        resources.log_path().unlink(missing_ok=True)
                        beside = resources.Admission("beside", timeout=0)
                        with self.assertRaisesRegex(TimeoutError, re.escape(waiting)):
                            with beside: self.fail("admitted")
                    (line,) = [json.loads(logged) for logged in resources.log_path().read_text().splitlines()]
                    self.assertEqual(line["identity"], beside.identity)
                    self.assertEqual((line["event"], line["holders"], line["wait"]["refusals"]), ("withdrawn", None, {"guard": 1}))
                    with self.assertRaisesRegex(RuntimeError, re.escape(f"Invalid inherited resource admission: {refused}")):
                        with resources.Admission("nested", timeout=0): self.fail("reused")
                    # A stop's first step, marking the job's own entry uncertain, changes nothing either.
                    held.interrupted()
                    self.assertEqual(guard.read_text(), text)
            guard.write_text(written)
        self.assertFalse(guard.exists())
        # A job leaving such a guard leaves it as it is, its own entry in it, for inspection with the rest.
        for failure in [None, RuntimeError]:
            with self.subTest(failure=failure):
                with contextlib.redirect_stderr(StringIO()), contextlib.suppress(RuntimeError):
                    with resources.Admission("leaving", timeout=0) as leaving:
                        owners = json.loads(guard.read_text())["owners"]
                        self.assertEqual(list(owners), [leaving.identity])
                        text = json.dumps({"vocaroEngineering": 1, "owners": {**owners, "stray": {"pid": os.getpid()}}})
                        guard.write_text(text)
                        if failure: raise failure("children may remain")
                self.assertEqual(guard.read_text(), text)
                guard.unlink()

    def test_a_gate_lock_held_at_the_namespaces_path_neither_holds_admission_back_nor_is_touched(self):
        # Admission took ExampleProject's former host gate lock at each attempt, so that a gate holding it refused
        # every session's heavy work. No checkout runs that gate any more, and admission ignores the lock (#25).
        lock = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"])
        if Path("/usr/bin/shlock").is_file():
            subprocess.run(["/usr/bin/shlock", "-f", str(lock), "-p", str(os.getppid())], check=True)
        else:
            lock.write_text(f"{os.getppid()}\n")
        held = lock.read_bytes()
        self.assertEqual(held.strip(), str(os.getppid()).encode())
        with contextlib.redirect_stderr(StringIO()) as error, resources.Admission("beside a gate", timeout=0) as admitted:
            self.assertEqual(len(admitted.descriptors), 1)
            self.assertEqual(lock.read_bytes(), held)
            # Nothing reads a holder of the retired lock: ExampleProject stopped in 657ba3272.
            self.assertFalse(hasattr(admitted, "legacy"))
        self.assertNotIn("waiting", error.getvalue())
        self.assertEqual(lock.read_bytes(), held)
        (line,) = [json.loads(text) for text in resources.log_path().read_text().splitlines()
                   if json.loads(text)["event"] == "admitted"]
        self.assertNotIn("wait", line)

    def test_a_shared_owner_cannot_forge_exclusive_admission(self):
        with resources.Admission("shared", timeout=0):
            token = json.loads(os.environ[resources.TOKEN])
            token["exclusive"] = True
            os.environ[resources.TOKEN] = json.dumps(token)
            with self.assertRaisesRegex(RuntimeError, "capability"):
                resources.inherited(exclusive=True)

    def test_forged_inherited_descriptor_is_rejected(self):
        os.environ[resources.TOKEN] = json.dumps({"schemaVersion": 1, "locks": [{"fd": 999999, "path": "/not-a-lock", "nonce": "bad"}]})
        with self.assertRaises(RuntimeError): resources.inherited()


class ReleaseTests(AdmissionCase):
    def test_a_killed_owner_does_not_strand_the_release_of_a_job_admitted_beside_it(self):
        # A job admitted beside one killed by SIGKILL changes only its own entry when it leaves.
        # Changing nothing stranded the queue for 80 minutes (2026-10-22): every job that finished
        # while the killed job's entry stood became another dead owner.
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        holder = ("import sys\nfrom queuekeeper import resources\n"
                  "with resources.Admission('killed', timeout=0):\n    print(flush=True)\n    sys.stdin.read()\n")
        environment = {**os.environ, "PYTHONPATH": host_isolation.pythonpath()}
        for failure in [None, RuntimeError]:
            with self.subTest(failure=failure):
                guard.unlink(missing_ok=True)
                # Closing its stdin releases the holder if an assertion fails before the kill.
                with subprocess.Popen([sys.executable, "-c", holder], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL, text=True, env=environment) as killed:
                    self.assertEqual(killed.stdout.readline(), "\n")
                    recorded = json.loads(guard.read_text())["owners"]
                    with contextlib.redirect_stderr(StringIO()), contextlib.suppress(RuntimeError):
                        with resources.Admission("beside", timeout=0) as beside:
                            killed.kill()
                            killed.wait()
                            if failure: raise failure("children may remain")
                owners = json.loads(guard.read_text())["owners"]
                if failure:
                    self.assertTrue(owners.pop(beside.identity).get("uncertain"))
                self.assertEqual(owners, recorded)
                # The killed job's entry is freed at the next attempt, its owner ended (vocaro/queuekeeper#23); the
                # uncertain entry of the job beside it, whose owner, this process, still runs, is counted as the slot it
                # held (#89), so exclusive work waits behind it only then.
                if failure:
                    with self.assertRaisesRegex(TimeoutError, "is uncertain and requires inspection"), \
                            contextlib.redirect_stderr(StringIO()):
                        with resources.Admission("blocked", exclusive=True, timeout=0): pass
                    self.assertEqual(set(json.loads(guard.read_text())["owners"]), {beside.identity})
                else:
                    with contextlib.redirect_stderr(StringIO()) as said, \
                            resources.Admission("admitted", exclusive=True, timeout=0) as admitted:
                        self.assertEqual(set(json.loads(guard.read_text())["owners"]), {admitted.identity})
                    self.assertIn(f"heavy: reclaimed killed (PID {killed.pid})", said.getvalue())

    def test_a_stop_signal_ends_the_command_then_releases_admission(self):
        # An agent's task stop sent qk admit SIGTERM, which ended it without leaving admission
        # while its command ran on in its own session (2026-10-22).
        root = Path(self.temp.name)
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        marker = root / "command.pid"
        command = [sys.executable, "-c", f"import os, pathlib, time\npathlib.Path({str(marker)!r}).write_text(str(os.getpid()))\ntime.sleep(120)"]
        (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Stop",
            "lanes": {"stopped": {"command": command, "resource": "heavy"}}}))
        launch = ("import sys\nfrom unittest.mock import patch\nfrom queuekeeper import cli\n"
                  "with patch.object(cli, 'refresh_policy', return_value='policy'), patch.object(cli, 'source_identity', return_value={}):\n"
                  "    raise SystemExit(cli.main(sys.argv[1:]))\n")
        entries = {"resources": [sys.executable, "-m", "queuekeeper.resources", "--", *command],
                   "admit": [sys.executable, "-c", launch, "--project", str(root), "admit", "--", *command],
                   "run": [sys.executable, "-c", launch, "--project", str(root), "run", "stopped"]}
        cases = [(entry, signal.SIGTERM) for entry in entries] + [("resources", signal.SIGHUP), ("resources", signal.SIGINT)]
        environment = {**os.environ, "PYTHONPATH": host_isolation.pythonpath()}
        for entry, number in cases:
            with self.subTest(entry=entry, signal=number.name):
                guard.unlink(missing_ok=True)
                marker.unlink(missing_ok=True)
                # Each signal as a terminal's foreground job has it, whatever the runner ignores.
                admitted = subprocess.Popen(entries[entry], cwd=root, env=environment, stderr=subprocess.DEVNULL,
                                            preexec_fn=host_isolation.default_signals)
                pid = birth = None
                try:
                    deadline = time.monotonic() + stretched(30)
                    while not (marker.exists() and marker.read_text()):
                        self.assertIsNone(admitted.poll(), "the command was never started")
                        self.assertLess(time.monotonic(), deadline, "the command was never started")
                        time.sleep(0.01)
                    pid = int(marker.read_text())
                    birth = resources.process_start(pid)
                    os.kill(admitted.pid, number)
                    self.assertEqual(admitted.wait(timeout=stretched(30)), -number)
                    self.assertNotEqual(resources.process_start(pid), birth, "the command outlived its stop")
                    self.assertFalse(guard.exists())
                    if entry != "resources":
                        receipts = {"admit": "admit", "run": "stopped"}
                        receipt = json.loads((root / ".build/queuekeeper" / receipts[entry] / "source.json").read_text())
                        self.assertEqual(receipt["outcome"], "failed-or-interrupted")
                        self.assertIn(f"Stopped by {number.name} after its command", receipt["error"])
                finally:
                    if admitted.poll() is None:
                        admitted.kill()
                        admitted.wait()
                    if pid is not None and resources.process_start(pid) == birth:
                        os.kill(pid, signal.SIGKILL)

    def test_a_task_stop_beside_a_finishing_job_strands_neither_entry(self):
        # A task stop signaled one job's whole process tree while another job ran beside it (#15,
        # 2026-10-22). The stopped job's entry died with its admitting process, and the job beside
        # it, finishing normally while that entry stood, left its own: two dead entries refused
        # every session's heavy work until attended recovery.
        root = Path(self.temp.name)
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        marker = root / "command.pids"
        # The command ends on SIGTERM, as the lane's script did, and has a child in its own session.
        command = [sys.executable, "-c", "import os, pathlib, subprocess, sys, time\n"
                   "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], start_new_session=True)\n"
                   f"pathlib.Path({str(marker)!r}).write_text(f'{{os.getpid()}} {{child.pid}}')\ntime.sleep(120)"]
        environment = {**os.environ, "PYTHONPATH": host_isolation.pythonpath()}
        stopped = subprocess.Popen([sys.executable, "-m", "queuekeeper.resources", "--", *command],
                                   cwd=root, env=environment, stderr=subprocess.DEVNULL,
                                   preexec_fn=host_isolation.default_signals)
        tree = {}
        try:
            deadline = time.monotonic() + stretched(30)
            while not (marker.exists() and len(marker.read_text().split()) == 2):
                self.assertIsNone(stopped.poll(), "the command was never started")
                self.assertLess(time.monotonic(), deadline, "the command was never started")
                time.sleep(0.01)
            with contextlib.redirect_stderr(StringIO()), resources.Admission("beside", timeout=0):
                # Claude Code's TaskStop sends SIGTERM to every process descended from the task.
                current, pending = processes.snapshot(), [stopped.pid]
                while pending:
                    pid = pending.pop()
                    tree[pid] = current[pid][2]
                    pending.extend(child for child, (parent, _group, _birth) in current.items() if parent == pid)
                self.assertLessEqual({int(pid) for pid in marker.read_text().split()}, tree.keys())
                for pid in tree:
                    with contextlib.suppress(ProcessLookupError): os.kill(pid, signal.SIGTERM)
                self.assertEqual(stopped.wait(timeout=stretched(30)), -signal.SIGTERM)
            survivors = [pid for pid, (_parent, _group, birth) in processes.snapshot().items() if tree.get(pid) == birth]
            self.assertEqual(survivors, [])
            self.assertFalse(guard.exists())
            with contextlib.redirect_stderr(StringIO()), resources.Admission("next", timeout=0): pass
        finally:
            if stopped.poll() is None:
                stopped.kill()
                stopped.wait()
            for pid, (_parent, _group, birth) in processes.snapshot().items():
                if tree.get(pid) == birth:
                    with contextlib.suppress(ProcessLookupError): os.kill(pid, signal.SIGKILL)

    def test_a_stop_that_cannot_confirm_every_process_ended_leaves_the_entry_uncertain(self):
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        real, roots, marked = processes.snapshot, [], []
        # Above macOS's PID limit, so no signal reaches a real process: it never ends.
        phantom = 99999999
        def observed():
            current = real()
            if not roots:
                roots.extend(pid for pid, (parent, group, _birth) in current.items() if parent == os.getpid() and group == pid)
                if roots: processes.request_stop(signal.SIGTERM)
            elif guard.exists():
                marked.append(json.loads(guard.read_text())["owners"][admission.identity].get("uncertain"))
            if roots: current[phantom] = (roots[0], phantom, "phantom")
            return current
        self.addCleanup(processes._stops.clear)
        with patch.object(processes, "snapshot", observed), patch.object(processes, "KILL_WAIT", 0.2), contextlib.redirect_stderr(StringIO()):
            with self.assertRaisesRegex(RuntimeError, "SIGTERM, but owned descendants have no confirmed terminal result"):
                with resources.Admission("stopped", timeout=0) as admission:
                    processes.supervise([sys.executable, "-c", "import time; time.sleep(30)"], cwd=self.temp.name,
                                        on_stop=admission.interrupted, kill_after=0.1)
        # Marked while the stop drained, in case SIGKILL had ended this process first.
        self.assertTrue(marked and all(marked))
        self.assertTrue(json.loads(guard.read_text())["owners"][admission.identity]["uncertain"])

    def test_a_timed_out_run_releases_admission_once_its_command_ended(self):
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        with contextlib.redirect_stderr(StringIO()), self.assertRaises(processes.TimedOut):
            with resources.Admission("timed out", timeout=0):
                processes.supervise([sys.executable, "-c", "import time; time.sleep(30)"], cwd=self.temp.name, timeout=0.2)
        self.assertFalse(guard.exists())
        with contextlib.redirect_stderr(StringIO()), resources.Admission("next", timeout=0): pass

    def test_a_timeout_that_cannot_confirm_every_process_ended_leaves_the_entry_uncertain(self):
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        real, roots = processes.snapshot, []
        # Above macOS's PID limit, so no signal reaches a real process: it never ends.
        phantom = 99999999
        def observed():
            current = real()
            if not roots:
                roots.extend(pid for pid, (parent, group, _birth) in current.items() if parent == os.getpid() and group == pid)
            if roots: current[phantom] = (roots[0], phantom, "phantom")
            return current
        with patch.object(processes, "snapshot", observed), patch.object(processes, "KILL_WAIT", 0.2), contextlib.redirect_stderr(StringIO()):
            with self.assertRaisesRegex(RuntimeError, "Timed out after 0.2s, but owned descendants have no confirmed terminal result"):
                with resources.Admission("timed out", timeout=0) as admission:
                    processes.supervise([sys.executable, "-c", "import time; time.sleep(30)"], cwd=self.temp.name, timeout=0.2,
                                        kill_after=0.1)
        self.assertTrue(json.loads(guard.read_text())["owners"][admission.identity]["uncertain"])

    def test_a_stop_before_the_command_starts_leaves_no_entry(self):
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        self.addCleanup(processes._stops.clear)
        processes.request_stop(signal.SIGTERM)
        with self.subTest("admitted"), contextlib.redirect_stderr(StringIO()):
            with self.assertRaisesRegex(processes.Interrupted, "before its command started"):
                with resources.Admission("admitted", timeout=0) as admission:
                    processes.supervise([sys.executable, "-c", "pass"], cwd=self.temp.name, on_stop=admission.interrupted)
            self.assertFalse(guard.exists())
        with self.subTest("queued"), contextlib.redirect_stderr(StringIO()):
            self.hold(0, 1, 2)
            # Without the stop this waits the whole minute and then times out. Fixed: the stop ends it at once, so
            # the minute only bounds a failure.
            with self.assertRaisesRegex(processes.Interrupted, "while waiting for admission"):
                with resources.Admission("queued", timeout=60): self.fail("admitted")
            self.assertFalse(guard.exists())

    def test_zero_test_failure_releases_a_confirmed_finished_lane(self):
        root = Path(self.temp.name)
        (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Zero",
            "lanes": {"empty": {"command": ["unused"], "resource": "heavy", "minimumTests": 1}}}))
        def finished(*args, **kwargs):
            kwargs["log_path"].write_text("Executed 0 tests, with 0 failures")
            return 0
        with patch.object(cli, "refresh_policy", return_value="policy"), patch.object(cli, "source_identity", return_value={}), patch.object(cli.processes, "run", side_effect=finished), contextlib.redirect_stderr(StringIO()):
            self.assertEqual(cli.main(["--project", str(root), "run", "empty"]), 2)
        self.assertFalse(Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard").exists())

    def test_a_lane_whose_timeout_leaves_a_process_unconfirmed_is_unmeasured_and_keeps_its_reservation(self):
        # On 2026-11-15 such a gate, 2235 tests passed and none failed, exited 2 and was sent back as failed.
        root = Path(self.temp.name)
        (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Slow",
            "lanes": {"slow": {"command": ["unused"], "resource": "heavy", "timeout": 1}}}))
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        self.addCleanup(guard.unlink, missing_ok=True)
        for timed_out, status in ((True, lane_results.UNMEASURED), (False, 2)):
            with self.subTest(timed_out=timed_out):
                guard.unlink(missing_ok=True)
                left = processes.Unconfirmed("Timed out after 1s, but 1 process(es) remain; reservation retained", timed_out)
                with patch.object(cli, "refresh_policy", return_value="policy"), \
                        patch.object(cli, "source_identity", return_value={}), \
                        patch.object(cli.processes, "run", side_effect=left), contextlib.redirect_stderr(StringIO()):
                    self.assertEqual(cli.main(["--project", str(root), "run", "slow"]), status)
                owners = json.loads(guard.read_text())["owners"]
                self.assertEqual([owner.get("uncertain") for owner in owners.values()], [True])
