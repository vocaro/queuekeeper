"""How admission identifies projects and lanes in the guard, wait messages and log."""
import contextlib
from io import StringIO
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

import host_isolation
from host_isolation import stretched
from queuekeeper import cli, offload_host, resources
from test_support.admission import LaneCase


class LaneLabelTests(LaneCase):
    """A lane run's admission label names its project, so that two projects' lanes of one name stay apart in
    waiting messages, the guard and the admission log (#51). A label a caller gives, an qk admit command
    line, and entries written before labels named the project are kept as they are."""
    LAUNCH = ("import sys\nfrom unittest.mock import patch\nfrom queuekeeper import cli\n"
              "with patch.object(cli, 'refresh_policy', return_value='policy'), "
              "patch.object(cli, 'source_identity', return_value={}):\n"
              "    raise SystemExit(cli.main(sys.argv[1:]))\n")
    QUICK = [sys.executable, "-c", "pass"]

    def setUp(self):
        super().setUp()
        # Placement offers work to the farm only when standard input is not redirected, which depends on how the
        # run was started (a terminal, /dev/null or a pipe): these tests pin it to not redirected (#399).
        patcher = patch.object(cli, "redirected_stdin", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def held(self, project, lane):
        """A command for project's lane that marks itself started, then runs until it is released."""
        started, released = (str(Path(self.temp.name) / f"{project}-{lane}.{state}") for state in ["started", "released"])
        return [sys.executable, "-c", f"import pathlib, time\npathlib.Path({started!r}).touch()\n"
                f"while not pathlib.Path({released!r}).exists(): time.sleep(0.01)\n"]

    def admit(self, root, command, *options):
        with patch.object(cli, "refresh_policy", return_value="policy"), \
                patch.object(cli, "source_identity", return_value={}), \
                contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()):
            self.assertEqual(cli.main(["--project", str(root), "admit", *options, "--", *command]), 0)

    def holding(self, root, lane, ready=None):
        """A run of root's lane in a process of its own, once ready() holds: by default, once its command started."""
        ready = ready or self.marker(root, lane, "started").exists
        environment = {**os.environ, "PYTHONPATH": host_isolation.pythonpath()}
        run = subprocess.Popen([sys.executable, "-c", self.LAUNCH, "--project", str(root), "run", lane],
                               env=environment, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        def end():
            if run.poll() is None:
                run.kill()
                run.wait()
        self.addCleanup(end)
        deadline = time.monotonic() + stretched(30)
        while not ready():
            self.assertIsNone(run.poll(), f"{root.name}'s {lane} ended early")
            self.assertLess(time.monotonic(), deadline, f"{root.name}'s {lane} never got ready")
            time.sleep(0.01)
        return run

    def release(self, root, lane, run):
        self.marker(root, lane, "released").touch()
        self.assertEqual(run.wait(timeout=stretched(30)), 0)

    def test_fresh_local_whole_lane_wait_identifies_the_configured_lane(self):
        suite = {"command": self.QUICK}
        root = self.project("Beta", suite=suite, local={**suite, "here": "it needs a local input"},
                            gate={"parallel": ["suite", "local"]})
        self.hold(0, 1, 2)
        original = resources.Admission._unobserve
        observed = []

        def unobserve(admission):
            try:
                waiter, = offload_host.admissions_now()["waiters"]
                observed.append(waiter.get("lane"))
            finally:
                original(admission)

        cases = [
            (("--here", "suite"), "suite"),
            (("local",), "local"),
            (("--here", "suite", "--", "filter"), None),
            (("--here", "gate"), None),
        ]
        with patch.object(resources.Admission, "_unobserve", unobserve):
            for words, identity in cases:
                with self.subTest(words=words):
                    status, error = self.run_lane(root, "--if-free", *words)
                    self.assertEqual(status, resources.BUSY, error)
                    self.assertEqual(observed.pop(), identity)

    def test_a_request_waiting_behind_another_projects_lane_names_that_project(self):
        alpha = self.project("Alpha", generate={"command": self.held("Alpha", "generate"), "resource": "heavy", "model": True},
                             gate={"command": self.QUICK, "resource": "exclusive"})
        beta = self.project("Beta", generate={"command": self.QUICK, "resource": "heavy", "model": True},
                            gate={"command": self.QUICK, "resource": "heavy"})
        # Alpha's generate holds the model, which Beta's generate waits for.
        generate = self.holding(alpha, "generate")
        status, error = self.run_lane(beta, "--if-free", "generate")
        self.assertEqual(status, resources.BUSY, error)
        self.assertRegex(error, r"heavy: waiting \(\d+s\): "
                         + re.escape("the on-device model, one run at a time, is held by Alpha generate\n"))
        self.assertNotIn("held by generate", error)
        self.release(alpha, "generate", generate)
        # Alpha's gate waits in the exclusive queue for a slot other work holds, and Beta's gate behind it.
        self.hold(0)
        queue = resources.slot_directory() / "exclusive-queue.json"
        gate = self.holding(alpha, "gate", queue.exists)
        status, error = self.run_lane(beta, "--if-free", "gate")
        self.assertEqual(status, resources.BUSY, error)
        self.assertRegex(error, r"heavy: waiting \(\d+s\): "
                         + re.escape("it waits behind exclusive work queued ahead of it: Alpha gate (its lane is configured as "
                                     "exclusive)\n"))
        self.assertNotIn("queued ahead of it: gate", error)
        gate.terminate()
        gate.wait(timeout=stretched(30))

    def test_the_guard_records_each_projects_lane_apart_beside_older_entries(self):
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        copy = Path(self.temp.name) / "guard.json"
        snapshot = [sys.executable, "-c", f"import shutil; shutil.copy({str(guard)!r}, {str(copy)!r})"]
        alpha = self.project("Alpha", gate={"command": self.held("Alpha", "gate"), "resource": "heavy"})
        beta = self.project("Beta", gate={"command": snapshot, "resource": "heavy"})
        # A running owner that a toolkit from before #51 recorded with the lane alone.
        older = {"pid": os.getpid(), "start": resources.process_start(os.getpid()), "label": "gate",
                 "exclusive": False, "model": False}
        resources.publish_guard(guard, {"vocaroEngineering": 1, "owners": {"older": older}})
        gate = self.holding(alpha, "gate")
        status, error = self.run_lane(beta, "gate")
        self.assertEqual(status, 0, error)
        owners = json.loads(copy.read_text())["owners"]
        self.assertEqual(sorted(owner["label"] for owner in owners.values()), ["Alpha gate", "Beta gate", "gate"])
        self.release(alpha, "gate", gate)
        # Each run removed its own entry and left the older one.
        self.assertEqual(json.loads(guard.read_text())["owners"], {"older": older})
        # A label a caller gives, and an qk admit command line, are recorded as they are.
        with contextlib.redirect_stderr(StringIO()), resources.Admission("warm push 0123abc", timeout=0) as push:
            self.assertEqual(json.loads(guard.read_text())["owners"][push.identity]["label"], "warm push 0123abc")
        self.admit(beta, snapshot)
        labels = sorted(owner["label"] for owner in json.loads(copy.read_text())["owners"].values())
        self.assertEqual(labels, sorted([" ".join(snapshot), "gate"]))

    def test_admission_log_lines_name_each_projects_lane_apart(self):
        alpha = self.project("Alpha", gate={"command": self.QUICK, "resource": "heavy"})
        beta = self.project("Beta", gate={"command": self.QUICK, "resource": "heavy"})
        for root in [alpha, beta]:
            self.assertEqual(self.run_lane(root, "gate")[0], 0)
        self.admit(beta, self.QUICK)
        # A request that stops waiting is logged under its project too.
        self.hold(0, 1, 2)
        self.assertEqual(self.run_lane(beta, "--if-free", "gate")[0], resources.BUSY)
        # The log keeps a label's first LABEL_LIMIT characters, which a long sys.executable can pass (#117).
        command = " ".join(self.QUICK)[:resources.LABEL_LIMIT]
        self.assertEqual([(line["event"], line["label"]) for line in self.lines()],
                         [("admitted", "Alpha gate"), ("ended", "Alpha gate"), ("admitted", "Beta gate"),
                          ("ended", "Beta gate"), ("admitted", command), ("ended", command), ("withdrawn", "Beta gate")])

    def test_a_lane_whose_admission_wait_runs_out_is_busy_not_an_eng_error(self):
        """Seen in the toolkit's queue on 2026-11-07: a gate waited 5104 s behind whole-host gates, and its
        TimeoutError, an OSError, made qk run exit 2, which the queue took for a failure (#268)."""
        from queuekeeper import remote
        ran = self.marker(Path("Beta"), "gate", "ran")
        beta = self.project("Beta", gate={"command": [sys.executable, "-c", f"open({str(ran)!r}, 'w')"],
                                          "resource": "heavy"})
        # Negative control: an OSError of queuekeeper's own, with the host free, is still queuekeeper's error, exit 2.
        with patch.object(cli, "admitted_tree", side_effect=OSError("the disk went away")):
            status, error = self.run_lane(beta, "gate")
        self.assertEqual(status, 2, error)
        self.assertIn("queuekeeper: the disk went away", error)
        self.assertFalse(ran.exists())
        self.hold(0, 1, 2)
        with patch.object(remote, "OVERFLOW_TIMEOUT", 0.2):
            status, error = self.run_lane(beta, "gate")
        self.assertEqual(status, resources.BUSY, error)
        self.assertIn("queuekeeper: gate not run on this Mac", error)
        self.assertIn("Resource queue busy", error)
        self.assertFalse(ran.exists())

    def test_the_summary_counts_two_projects_lanes_of_one_name_apart_from_each_other_and_older_lines(self):
        log = resources.log_path()
        log.parent.mkdir(parents=True, exist_ok=True)
        # Lines a toolkit from before #51 wrote, with the lane alone.
        log.write_text("".join(json.dumps({"time": moment, "event": event, "identity": "older", "pid": 1, "kind": "heavy",
                                           "label": "gate", **fields}) + "\n" for moment, event, fields in [
            ("2026-10-20T08:00:00+00:00", "admitted", {"slots": [0], "waited": 0}),
            ("2026-10-20T08:01:00+00:00", "ended", {"slots": [0], "held": 60, "outcome": "released"})]))
        alpha = self.project("Alpha", gate={"command": self.QUICK, "resource": "heavy"})
        beta = self.project("Beta", gate={"command": self.QUICK, "resource": "heavy"})
        for root in [alpha, beta, alpha]:
            self.assertEqual(self.run_lane(root, "gate")[0], 0)
        with contextlib.redirect_stderr(StringIO()), resources.Admission("warm push 0123abc", timeout=0): pass
        with contextlib.redirect_stdout(StringIO()) as output:
            self.assertEqual(cli.main(["--project", self.temp.name, "admissions", "log"]), 0)
        groups = [line.split(";")[0] for line in output.getvalue().splitlines() if line.startswith("  ")]
        self.assertEqual(groups, ["  Alpha gate: 2 admitted", "  Beta gate: 1 admitted", "  gate: 1 admitted",
                                  "  warm push 0123abc: 1 admitted"])
        self.assertIn("  gate: 1 admitted; waited mean 0s, max 0s; held mean 1m00s, max 1m00s, total 1m00s; "
                      "ends released 1", output.getvalue())

    def test_each_runs_admission_line_says_whether_eng_offered_it_to_the_farm_mac_and_why_it_ran_here(self):
        # The positive controls: a lane that stays here, qk run --here, qk admit --here, and a lane and a plain qk
        # admit that queuekeeper offered first, which with no other Mac configured are declined, each say so on their
        # admitted line (qk admit is offered first since the owner's decision of 2026-11-07).
        root = self.project("Alpha", gate={"command": self.QUICK, "resource": "heavy"},
                            device={"command": self.QUICK, "resource": "heavy", "here": "it needs this Mac's iPhone"})
        for arguments in [["device"], ["--here", "gate"], ["gate"]]:
            self.assertEqual(self.run_lane(root, *arguments)[0], 0)
        self.admit(root, self.QUICK, "--here")
        self.admit(root, self.QUICK)
        # Work another Mac runs for another Mac says which sent it.
        with patch.dict(os.environ, {"QUEUEKEEPER_DISPATCHED_FROM": "Sender"}):
            self.assertEqual(self.run_lane(root, "--here", "gate")[0], 0)
        # The negative control: a caller's own admission names no placement.
        with contextlib.redirect_stderr(StringIO()), resources.Admission("warm push 0123abc", timeout=0): pass
        admitted = [line for line in self.lines() if line["event"] == "admitted"]
        placements = [line.get("placement") for line in admitted]
        offered = [placements[2], placements[4]]
        self.assertEqual(placements[:2] + placements[3:4] + placements[5:], [
            {"offered": False, "because": "the lane says: it needs this Mac's iPhone"},
            {"offered": False, "because": "--here"},
            {"offered": False, "because": "qk admit --here"},
            {"dispatchedFrom": "Sender"}, None])
        for placement in offered:
            self.assertEqual(placement, {"offered": True, "because": "the farm has no other Mac that takes work now"})
        entries = [resources.read_entry(json.dumps(line)) for line in admitted]
        self.assertEqual([resources.placed(entry) for entry in entries[:2] + entries[3:4] + entries[5:]], [
            ("never", "a lane that stays on this Mac"), ("never", "qk run --here"),
            ("never", "qk admit --here"), ("sent", "sent by Sender"), ("unrecorded", "a command")])
        self.assertEqual([resources.placed(entries[index])[0] for index in (2, 4)], ["declined", "declined"])
        # A line an earlier toolkit wrote, when qk admit without --verify ran here, keeps its category.
        self.assertEqual(resources.placed({"placement": {"offered": False, "because": "qk admit runs here without "
                                                         "--verify"}}), ("never", "qk admit without --verify"))
        # qk admissions usage reads this log, and says why it cannot read another Mac's.
        with contextlib.redirect_stdout(StringIO()) as output:
            self.assertEqual(cli.main(["--project", self.temp.name, "admissions", "usage"]), 0)
        text = output.getvalue()
        self.assertIn("  never offered to another Mac: 3, held ", text)
        self.assertIn("    qk run --here: 1, held ", text)
        self.assertIn("    qk admit --here: 1, held ", text)
        self.assertIn("  offered to another Mac and declined: 2, held ", text)
        self.assertIn("  the farm's other Macs: log unavailable: the farm has no other Mac that takes work now", text)

    def test_a_project_without_a_name_is_named_by_its_checkout(self):
        root = Path(self.temp.name) / "Gamma"
        root.mkdir()
        self.assertEqual(cli.lane_label(root, {"name": "Alpha"}, "gate"), "Alpha gate")
        self.assertEqual(cli.lane_label(root, {}, "gate"), "Gamma gate")
        # A linked worktree, named for its session, takes its main checkout's name.
        private = root / ".git/worktrees/session"
        private.mkdir(parents=True)
        (private / "commondir").write_text("../..\n")
        worktree = Path(self.temp.name) / "session"
        worktree.mkdir()
        (worktree / ".git").write_text(f"gitdir: {private}\n")
        self.assertEqual(cli.lane_label(worktree, {}, "gate"), "Gamma gate")
