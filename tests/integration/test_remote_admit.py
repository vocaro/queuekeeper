"""RemoteAdmitTests, one of the integration.test_remote modules (vocaro/queuekeeper#631). `qk admit`: which Mac runs
a command, what it keeps here and what comes back."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import cli, config, offload_host, remote, resources
from queuekeeper import plugins
import host_isolation
from test_support import apple_host
from host_isolation import stretched
from test_support.remote_farm import RemoteCase, DUO, PHONE, commit_all, git

# Shard these individually, as the fake-farm dispatch tests of test_remote are: together their real Queuekeeper runs
# can bound the suite.
shard_by = "test"


class RemoteAdmitTests(RemoteCase):
    """`qk admit`: which Mac runs a command, what it keeps here and what comes back."""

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

    def test_each_way_to_ask_for_the_whole_mac_is_recorded_as_itself(self):
        """vocaro/queuekeeper#735"""
        settings = self.project / "queuekeeper.json"
        project = json.loads(settings.read_text())
        command = [sys.executable, "-c", "print('ran')"]
        project["lanes"].update({"timed": {"command": command, "resource": "exclusive"},
                                 "suites": {"command": command, "wholeHost": True},
                                 "wide": {"command": command, "width": 64}, "plain": {"command": command}})
        settings.write_text(json.dumps(project))
        for work, source, width in ((("admit", "--here", "--exclusive", "--", "true"), "exclusiveOption", None),
                                    (("admit", "--here", "--", "true"), None, None),
                                    (("run", "--here", "timed"), "exclusiveLane", None),
                                    (("run", "--here", "suites"), "wholeHostLane", None),
                                    (("run", "--here", "wide"), "laneWidth", 64),
                                    (("run", "--here", "plain"), None, None)):
            with self.subTest(work=work), patch.dict(os.environ, {"HEAVY_QUIET_SECONDS": "0"}):
                status, output, error = self.qk(*work)
                self.assertEqual(status, 0, output + error)
                entry = [entry for entry in resources.read_log()[0] if entry["event"] == "admitted"][-1]
                self.assertEqual((entry.get("slotSource"), entry.get("askedWidth"), entry["foreground"]),
                                 (source, width, False))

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

    def test_admit_sends_a_command_to_the_farm_mac_to_run_in_the_matching_directory(self):
        probe = self.probe()
        (self.project / "pkg/new.txt").write_text("uncommitted\n")
        status, output, error = self.admit_in(self.project / "pkg", "--", *probe)
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.ran_in(), (self.checkout(0) / "pkg").resolve())
        receipt = json.loads((self.project / ".build/queuekeeper/remote/admit/source.json").read_text())
        self.assertEqual((receipt["ranOn"], receipt["subdirectory"], receipt["snapshot"]), ("fake", "pkg", True))
        self.assertEqual((receipt["result"]["receipt"]["ranOn"], receipt["result"]["receipt"]["directory"]),
                         (offload_host.mac_name(), str((self.checkout(0) / "pkg").resolve())))
        self.assertFalse((self.project / ".build/queuekeeper/admit").exists())
        # From the checkout's root it runs in the root there.
        status, output, error = self.admit_in(self.project, "--", *probe)
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.ran_in(), self.checkout(0).resolve())
        # Another Mac that exclusive work holds has no spare capacity by its reading, so this Mac takes the
        # command at once, as it takes a lane.
        with self.busy_farm_mac():
            status, output, error = self.admit_in(self.project / "pkg", "--", *probe)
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
            status, output, error = self.admit_in(self.project / "pkg", "--", *probe)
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
        # A socket, as a program may give the command it starts, carries input too, also once its sender has ended.
        sender, receiver = socket.socketpair()
        with sender, receiver:
            sender.sendall(b"socket input\n")
            sender.shutdown(socket.SHUT_WR)
            result = subprocess.run(launcher, stdin=receiver, **options)
        self.assertEqual((result.returncode, result.stdout), (0, b"socket input\n"), result.stderr.decode())
        # One still open with nothing sent may yet be, so the command stays, and says how to let it go.
        sender, receiver = socket.socketpair()
        with sender, receiver:
            result = subprocess.run([*launcher[:-1], "pass"], stdin=receiver, **options)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        receipt = json.loads((build / "admit/source.json").read_text())
        self.assertEqual(receipt["ranOn"], "this Mac")
        self.assertIn("a socket that may carry input", receipt["hereBecause"])
        self.assertIn("</dev/null lets another Mac run it", result.stderr.decode())
        self.assertFalse((build / "remote/admit").exists())
        # A socket that ended with nothing sent supplies only the EOF that /dev/null does, so another Mac may run it.
        sender, receiver = socket.socketpair()
        with receiver:
            sender.close()
            result = subprocess.run(launcher, stdin=receiver, **options)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(json.loads((build / "remote/admit/source.json").read_text())["ranOn"], "fake")
        shutil.rmtree(build / "remote/admit")
        # /dev/null supplies no payload, so the same command can still take the ready farm Mac.
        result = subprocess.run(launcher, stdin=subprocess.DEVNULL, **options)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        receipt = json.loads((build / "remote/admit/source.json").read_text())
        self.assertEqual(receipt["ranOn"], "fake")

    def test_admit_sends_a_command_whose_paths_hold_a_uuid_to_the_farm_mac(self):
        # A session's scratchpad path holds its UUID (#116), which names no simulator, nor does one in another word.
        probe = self.probe()
        # Nor does one in a file path argument, as a word of its own outside simctl, or after another option (#142).
        scratchpad = f"/private/tmp/claude-501/-Users-owner-project/{DUO.lower()}/scratchpad/venv/bin/python"
        status, output, error = self.admit_in(self.project, "--", *probe, f"--run={DUO}-1",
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

    def test_admit_keeps_here_what_the_farm_mac_could_not_run_as_it_runs_here(self):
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
        for directory, words, said in cases:
            with self.subTest(said), patch.dict(os.environ, {"FAKE_UNREACHABLE": "1"} if "reached" in said else {}):
                status, output, error = self.admit_in(directory, "--", *probe, *words)
                self.assertEqual(status, 0, output + error)
                self.assertEqual(self.ran_in(), directory.resolve())
                self.assertIn(f"queuekeeper: running the command on this Mac: {said}", error)
                receipt = json.loads((self.project / ".build/queuekeeper/admit/source.json").read_text())
                self.assertEqual(receipt["ranOn"], "this Mac")
                self.assertIn(said, receipt["hereBecause"])
        self.assertFalse((self.home / remote.ROOT / "checkouts").exists())
        # Nested in an admission, it runs inside it, here.
        inner = [sys.executable, str(self.toolkit / "bin/qk"), "admit", "--", *probe]
        status, output, error = self.admit_in(self.project, "--here", "--", "/bin/sh", "-c",
                                              f"exec {shlex.join(inner)} 2>/dev/null")
        self.assertEqual(status, 0, output + error)
        self.assertEqual(self.ran_in(), self.project.resolve())
        self.assertFalse((self.home / remote.ROOT / "checkouts").exists())
        # A misconfigured Mac stops it, and nothing runs here.
        shutil.rmtree(self.project / ".build/queuekeeper/admit")
        self.ran.unlink()
        with patch.dict(os.environ, {"FAKE_DENIED": "1"}):
            status, output, error = self.admit_in(self.project, "--", *probe)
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

    HINT = "this failed on fake, and counts as a failure here would; its log is "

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
                self.assertNotIn(self.HINT, error)
                self.assertNotIn("--here", error)
                self.assertIn("no verdict: fake lacks `quarto`", error)
                self.assertIn("declare `quarto` in a toolchain under `toolchains`", error)
                self.assertIn("`qk remote setup --toolchain LABEL --host fake`", error)
                self.assertIn("running the command again on this Mac", error)

    def test_a_tool_no_mac_has_leaves_the_failure_with_the_hint(self):
        text = "FileNotFoundError: [Errno 2] No such file or directory: 'quarto-nobody-has'"
        status, output, error = self.admit_in(self.project, "--", *self.says(text))
        self.assertEqual(status, 1, output + error)
        self.assertEqual(len(self.ran.read_text().splitlines()), 1)
        self.assertIn(self.HINT, error)
        self.assertNotIn("no verdict", error)
        self.assertNotIn("toolchain", error)

    def test_a_declared_tool_another_mac_lacks_names_its_toolchain_and_label(self):
        verify = {"command": ["/opt/quarto/bin/quarto", "--version"]}
        for toolchain, declared in ({"quarto-2": {"verify": verify}}, True), ({"quarto": {"verify": {"path": "/q"}}}, True), \
                ({"q": {"verify": {"python": "quarto", "imports": ["json"]}}}, True), ({"pandoc": {"verify": {"path": "/p"}}}, False):
            with self.subTest(toolchain=toolchain):
                said = remote.missing_tool_advice({"toolchains": {"book-tools": {"tools": toolchain}}}, "quarto", "studio")
                self.assertEqual("`qk admit --label book-tools -- COMMAND`" in said, declared)
                self.assertEqual("declare `quarto`" in said, not declared)
                self.assertIn("--host studio", said)
                self.assertNotIn("--here", said)

    def test_an_ordinary_failure_says_where_it_ran_and_not_to_run_it_here(self):
        with self.with_tool("quarto"):
            status, output, error = self.admit_in(self.project, "--", *self.says("FAIL: test_it (tests.Example)"))
        self.assertEqual(status, 1, output + error)
        self.assertEqual(len(self.ran.read_text().splitlines()), 1)
        self.assertIn(self.HINT, error)
        log = Path(error.split(self.HINT, 1)[1].splitlines()[0])
        self.assertIn("FAIL: test_it", log.read_text())
        self.assertNotIn("--here", error)
        self.assertNotIn("no verdict", error)

    def test_a_run_that_passed_has_no_hint_even_when_it_says_a_tool_was_not_found(self):
        with self.with_tool("quarto"):
            status, output, error = self.admit_in(self.project, "--", *self.says("zsh: command not found: quarto", 0))
        self.assertEqual(status, 0, output + error)
        self.assertNotIn(self.HINT, error)
        self.assertNotIn("no verdict", error)

    def test_a_queue_gates_command_that_lacks_a_tool_is_misconfigured_and_does_not_run_here(self):
        with self.with_tool("quarto"), patch.dict(os.environ, {remote.QUEUE_GATE: "1"}):
            status, output, error = self.admit_in(self.project, "--", *self.says("zsh: command not found: quarto"))
        self.assertEqual(status, remote.MISCONFIGURED, output + error)
        self.assertEqual(len(self.ran.read_text().splitlines()), 1)
        self.assertIn("no verdict: fake lacks `quarto`", error)

    def test_plain_admit_goes_to_the_farm_mac_first_and_here_keeps_it_on_this_mac(self):
        # The owner's decision, 2026-11-07: qk admit is offered as a lane is, another Mac first.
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
        self.assertIn("only a command whose products you need on this Mac takes `--here`", error)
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
                    "/Library/Developer/CommandLineTools",
                    "pkg/README.md", "./pkg", "https://example.com/a/b", "--flag", *([which] if which else []),
                    # Each shared root bare as its trailing-slash spelling, as a PATH assignment names them (#379).
                    "PATH=/usr/bin:/bin:/usr/sbin:/sbin", "/bin", "/sbin/", "/usr", "/dev", "/opt/homebrew",
                    "/Library/Developer"]
        self.assertIsNone(remote.local_paths(controls, top))
        # What a plugin says the Macs share, and nothing it does not.
        with patch.object(remote.plugins, "SHARED_PATHS", [lambda path: path.startswith("/Applications/Tool.app")]):
            self.assertIsNone(remote.local_paths(["/Applications/Tool.app/bin/tool"], top))
            self.assertIn("a path outside the checkout", remote.local_paths(["/Applications/Other.app"], top))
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

    @contextlib.contextmanager
    def reading_the_shell(self):
        """The variables a runner of a plugin's, `qk example cargo`, reads from the shell: one the project's name
        begins, a stand-in for a plugin's own setting. The shell sets EXAMPLE_FONTS. Yields the commands that
        were offered to another Mac, none of which runs."""
        offered = []
        def make(offer):
            if offer.refused is None: offered.append(offer)
            offer.status = offer.refused or 0
        reads = lambda config, environ: sorted({f"{config['name'].upper()}_FONTS"} & environ.keys())
        with patch.object(plugins, "CALLER_VARIABLES", {("example", "cargo"): reads}), \
                patch.object(remote.Offer, "make", make), patch.dict(os.environ, {"EXAMPLE_FONTS": "a-secret"}):
            yield offered

    def refusal(self, *command):
        """Why another Mac is not offered command, or None where it is."""
        offer = remote.first_command(self.project, config.load(self.project), list(command), [])
        return offer.refused

    def test_admit_keeps_here_a_runner_that_reads_a_variable_from_the_shell_and_names_it(self):
        """vocaro/queuekeeper#716: written after `qk admit --`, such a runner went to another Mac without it."""
        tool = Path(self.temp.name) / "tools"
        tool.mkdir()
        host_isolation.executable(tool / "qk", "#!/bin/sh\necho 'the runner ran here'\n")
        with self.reading_the_shell() as offered, \
                patch.dict(os.environ, {"PATH": f"{tool}{os.pathsep}{os.environ['PATH']}"}):
            status, output, error = self.admit_in(self.project, "--", "qk", "example", "cargo", "test")
        self.assertEqual((status, offered), (0, []), output + error)
        self.assertIn("it reads EXAMPLE_FONTS from this shell, whose variables do not go to another Mac", error)
        self.assertIn("`qk admit -- env NAME=VALUE COMMAND`", error)
        self.assertNotIn("a-secret", output + error)
        receipt = json.loads((self.project / ".build/queuekeeper/admit/source.json").read_text())
        self.assertIn("EXAMPLE_FONTS", receipt["hereBecause"])
        self.assertNotIn("a-secret", receipt["hereBecause"])

    def test_admit_finds_such_a_runner_however_its_command_is_written(self):
        runner = ("example", "cargo", "test")
        self.enterContext(contextlib.chdir(self.project))
        with self.reading_the_shell():
            for before in (["qk"], ["python3", "scripts/qk"], ["bin/qk"], ["qk", "--project", "."],
                           ["python3", "scripts/qk", "--project=."], ["env", "OTHER=1", "qk"], ["nice", "qk"],
                           ["env", "-u", "OTHER", "python3", "scripts/qk"]):
                with self.subTest(before): self.assertIn("it reads EXAMPLE_FONTS", self.refusal(*before, *runner) or "")
            # What the command gives travels with it, and what it takes away is not read.
            for before in (["env", "EXAMPLE_FONTS=large", "qk"], ["/usr/bin/env", "OTHER=1", "EXAMPLE_FONTS=", "qk"],
                           ["env", "-u", "EXAMPLE_FONTS", "python3", "scripts/qk"], ["env", "-i", "PATH=/bin", "qk"]):
                with self.subTest(before): self.assertIsNone(self.refusal(*before, *runner))
            for other in (["qk", "example", "list"], ["cargo", "test"], ["qk"]):
                with self.subTest(other): self.assertIsNone(self.refusal(*other))
            with patch.dict(os.environ):
                del os.environ["EXAMPLE_FONTS"]
                self.assertIsNone(self.refusal("qk", *runner))

    def test_admit_reads_what_such_a_runner_takes_from_the_project_its_command_names(self):
        (self.project / "sub").mkdir()
        (self.project / "sub/queuekeeper.json").write_text(json.dumps(
            {"schemaVersion": 1, "name": "Sub", "lanes": {}}))
        self.enterContext(contextlib.chdir(self.project))
        named = ("qk", "--project", "sub", "example", "cargo")
        with self.reading_the_shell():
            self.assertIsNone(self.refusal(*named))
            with patch.dict(os.environ, {"SUB_FONTS": "1"}):
                self.assertIn("it reads SUB_FONTS from", self.refusal(*named))
            # One that cannot be read says nothing of the command, which fails by itself.
            self.assertIsNone(self.refusal("qk", "--project", "missing", "example", "cargo"))

    def test_remote_admit_warns_of_a_variable_such_a_runner_reads_and_goes_there(self):
        with self.reading_the_shell(), patch.object(remote, "execute", return_value=0) as execute, \
                patch.object(remote, "brought_back", side_effect=lambda root, sent, status, **_: status):
            status, output, error = self.qk("remote", "admit", "--", "qk", "example", "cargo", "test")
            self.assertEqual((status, execute.call_count), (0, 1), output + error)
            self.assertIn("it reads EXAMPLE_FONTS from this shell, whose variables do not go to another Mac", error)
            self.assertIn("`qk remote admit -- env NAME=VALUE COMMAND`", error)
            self.assertNotIn("a-secret", output + error)
            _, _, error = self.qk("remote", "admit", "--", "env", "EXAMPLE_FONTS=large", "qk", "example", "cargo", "test")
            self.assertNotIn("EXAMPLE_FONTS from", error)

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


if __name__ == "__main__":
    unittest.main()
