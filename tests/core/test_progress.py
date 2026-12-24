import contextlib
from io import StringIO
import json
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import host_isolation
from host_isolation import stretched
from queuekeeper import cli, config, lane_progress, lane_results, offload_host, parallel, pre_push, processes, progress, resources


class PolicyTests(unittest.TestCase):
    def test_a_members_own_history_wins_else_its_groups_holds_bound_its_quiet_time(self):
        for own, expected in (([], 90), ([2] * 5, 3)):
            with patch.object(offload_host, "past_holds", return_value={"test member": own, "test group": [60] * 5}):
                settings = progress.policy({}, "test member", "test group")
            self.assertEqual(settings["seconds"], expected)
            self.assertEqual(settings["action"], "stop")
            self.assertIn("test member" if own else "test group", settings["reason"])

    def test_five_local_holds_enable_the_same_measured_bound_as_doctor_without_its_display_floor(self):
        for held in ([], [2] * 4, [1, 2, 3, 4, 6]):
            with self.subTest(held=held), patch.object(offload_host, "past_holds", return_value={"test gate": held}) as read:
                policy = progress.policy({}, "test gate")
            read.assert_called_once_with({"test gate"})
            self.assertEqual(policy["action"], "stop" if len(held) >= 5 else "report")
            self.assertEqual(policy["seconds"], 9 if len(held) >= 5 else 900)
        with patch.object(offload_host, "past_holds", return_value=None):
            self.assertEqual(progress.policy({}, "test gate")["action"], "report")

    def test_explicit_report_and_stop_override_history_and_self_wrappers_have_no_default(self):
        with patch.object(offload_host, "past_holds") as read:
            for action in ("report", "stop"):
                setting = {"seconds": 60, "action": action, "reason": "measured by the project"}
                self.assertIs(progress.policy({"stall": setting}, "test gate"), setting)
            self.assertIsNone(progress.policy({"resource": "self"}, "test gate"))
            self.assertIsNone(progress.policy({}))
        read.assert_not_called()

    def test_default_monitor_reports_with_less_history_and_leaves_cpu_or_output_progress_alone(self):
        for channel in ("quiet", "cpu", "output", "little-history"):
            held = [2] * (4 if channel == "little-history" else 5)
            with self.subTest(channel=channel), tempfile.TemporaryDirectory() as folder, \
                    patch.object(offload_host, "past_holds", return_value={"test gate": held}):
                settings = progress.policy({"unmovedMinutes": .05}, "test gate")
                log = Path(folder) / "run.log"
                log.touch()
                monitor = progress.Monitor(settings, log, None)
                used = [0]
                with patch.object(progress, "cpu", side_effect=lambda *_a, **_k: {1: ("born", used[0])}), \
                        contextlib.redirect_stderr(StringIO()) as error:
                    for moment in range(5):
                        if channel == "cpu": used[0] = moment
                        if channel == "output": log.write_text(str(moment))
                        with patch.object(progress.time, "monotonic", return_value=moment), \
                                patch.object(progress.time, "time", return_value=moment):
                            detail = monitor.observe({1: "born"})
                        self.assertEqual(bool(detail), channel == "quiet" and moment >= 3)
                if channel == "little-history":
                    self.assertIn("action report", error.getvalue())
                    self.assertEqual(monitor.last["state"], "quiet")


class QuietTests(unittest.TestCase):
    def test_only_consecutive_observed_quiet_time_counts(self):
        quiet = progress.Quiet()
        for now in range(5): self.assertEqual(quiet.sample(now, now, "same"), now)
        self.assertIsNone(quiet.sample(5, 5, None))
        self.assertEqual(quiet.sample(6, 6, "same"), 0)
        self.assertEqual(quiet.sample(7, 7, "same"), 1)
        self.assertEqual(quiet.sample(8, 8, "new output"), 0)

    def test_host_sleep_delayed_observation_and_clock_changes_reset_the_interval(self):
        for now, wall in ((2, 50), (50, 50), (2, -1), (-1, 2)):
            with self.subTest(now=now, wall=wall):
                quiet = progress.Quiet()
                quiet.sample(0, 0, "same")
                quiet.sample(1, 1, "same")
                self.assertIsNone(quiet.sample(now, wall, "same"))
                self.assertEqual(quiet.sample(now + 1, wall + 1, "same"), 0)

    def test_cpu_only_output_only_process_exit_and_pid_reuse_are_progress(self):
        quiet = progress.Quiet()
        states = [({1: ("born", 0)}, (2, 3, 0)), ({1: ("born", 1)}, (2, 3, 0)),
                  ({1: ("born", 1)}, (2, 3, 8)), ({1: ("reused", 0)}, (2, 3, 8)),
                  ({2: ("new", 0)}, (2, 3, 8))]
        for now, state in enumerate(states): self.assertEqual(quiet.sample(now, now, state), 0)


class CpuTests(unittest.TestCase):
    """What ps is read to say: the path for other systems, and for a Mac whose kernel cannot be asked."""
    def setUp(self):
        if not self._testMethodName.startswith("test_real_"):
            patcher = patch.object(progress, "native_readings", return_value=None)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_owned_trees_keep_separate_cpu_readings_when_a_child_pid_is_reused(self):
        first = "Tue Nov 10 12:30:00 2026"
        later = "Tue Nov 10 12:30:01 2026"
        left, right, child = 120, 130, 140
        # The left tree still expects the original child. Its next PID selection contains
        # a valid root row alongside the replacement, so a partial sample must not pass.
        output = [f"{left} {first} 00:01.25\n{child} {first} 00:00.25\n",
                  f"{left} {first} 00:02.25\n{child} {later} 00:00.50\n",
                  f"{right} {first} 00:03.25\n{child} {later} 00:00.50\n"]
        with patch.object(offload_host, "listing_output", side_effect=[
                subprocess.CompletedProcess([], 0, rows, "") for rows in output]) as run:
            left_identities = {left: first, child: first}
            self.assertEqual(progress.cpu(left_identities), {left: (first, 1.25), child: (first, 0.25)})
            # The replacement child is a gone identity, not a reading for the left tree.
            self.assertEqual(progress.cpu(left_identities), {left: (first, 2.25)})
            self.assertEqual(progress.cpu({right: first, child: later}),
                             {right: (first, 3.25), child: (later, 0.5)})
        self.assertEqual([call.args[0][-1] for call in run.call_args_list], ["120,140", "120,140", "130,140"])

    def test_cpu_reads_exact_pid_and_start_and_supported_clock_forms(self):
        birth = "Tue Nov 10 12:30:00 2026"
        for clock, seconds in (("00:01.25", 1.25), ("01:02:03", 3723), ("2-01:02:03", 176523)):
            result = subprocess.CompletedProcess([], 0, f" 123 {birth} {clock}\n", "")
            with self.subTest(clock=clock), patch.object(offload_host, "listing_output", return_value=result):
                self.assertEqual(progress.cpu({123: birth}), {123: (birth, seconds)})
                self.assertIsNone(progress.cpu({123: "another birth"}))
                self.assertIsNone(progress.cpu({124: birth}))

    def test_a_busy_mac_that_answers_late_does_not_make_a_live_process_look_gone(self):
        # vocaro/queuekeeper#516: `ps` took over a second under a gate's load, and the answer was dropped.
        pid = os.getpid()
        def late(command, **options):
            self.assertGreater(options["timeout"], 1)
            return subprocess.CompletedProcess(command, 0, f"{pid} Tue Nov 10 12:30:00 2026\n", "")
        with patch.object(lane_progress.subprocess, "run", side_effect=late):
            self.assertEqual(lane_progress.start(pid), "Tue Nov 10 12:30:00 2026")

    def test_missing_malformed_or_timed_out_cpu_is_unobservable(self):
        for value in (subprocess.CompletedProcess([], 1, "", "denied"),
                      subprocess.CompletedProcess([], 0, "malformed", ""),
                      subprocess.TimeoutExpired("ps", 1), OSError("missing")):
            options = {"side_effect": value} if isinstance(value, Exception) else {"return_value": value}
            with self.subTest(value=value), patch.object(offload_host, "listing_output", **options):
                self.assertIsNone(progress.cpu({123: "birth"}))
        self.assertIsNone(progress.cpu({}))

    def test_unavailable_cpu_distinguishes_missing_processes_from_bad_listings(self):
        birth = "Tue Nov 10 12:30:00 2026"
        row = f"123 {birth} 00:01.25\n"
        cases = (
            ({}, None, "no-identities"),
            ({123: birth}, subprocess.CompletedProcess([], 1, "", ""), "missing-identity"),
            ({123: birth, 124: birth}, subprocess.CompletedProcess([], 0, "", ""), "missing-identity"),
            ({123: "old birth"}, subprocess.CompletedProcess([], 0, row, ""), "changed-identity"),
            ({123: birth}, subprocess.CompletedProcess([], 0, row.replace("00:01.25", "bad"), ""), "malformed-output"),
            ({123: birth}, subprocess.CompletedProcess([], 1, "", "denied"), "process-list-failed"),
            ({123: birth}, OSError("ps unavailable"), "process-list-failed"),
            ({123: birth}, subprocess.TimeoutExpired("ps", 1), "process-list-timeout"),
        )
        for identities, result, expected in cases:
            options = {"side_effect": result} if isinstance(result, Exception) else {"return_value": result}
            reasons = []
            with self.subTest(result=result), patch.object(offload_host, "listing_output", **options) as run:
                self.assertIsNone(progress.cpu(identities, unavailable=lambda reason, _evidence: reasons.append(reason)))
                self.assertEqual(reasons, [expected])
                self.assertEqual(run.call_count, bool(identities))

    def test_a_child_that_exited_before_the_query_does_not_hide_the_survivors(self):
        # vocaro/queuekeeper#75: a gate churns short-lived children, and one exited PID
        # made every sample "missing-identity" while the tree's other work was readable.
        birth, other = "Tue Nov 10 12:30:00 2026", "Tue Nov 10 12:31:00 2026"
        rows = f"123 {birth} 00:01.25\n125 {other} 00:00.10\n"
        identities = {123: birth, 124: birth, 125: birth}
        left, reasons = [], []
        with patch.object(offload_host, "listing_output",
                          return_value=subprocess.CompletedProcess([], 0, rows, "")):
            found = progress.cpu(identities, gone=lambda *args: left.append(args),
                                 unavailable=lambda reason, _evidence: reasons.append(reason))
        self.assertEqual(found, {123: (birth, 1.25)})
        self.assertEqual(left, [([124, 125], [125])])
        self.assertEqual(reasons, [])

    def test_real_ps_observes_a_tree_that_loses_a_child_mid_census(self):
        birth = " ".join(processes.snapshot()[os.getpid()][2].split())
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        gone = []
        found = progress.cpu({os.getpid(): birth, child.pid: birth}, gone=lambda *args: gone.append(args))
        self.assertEqual(set(found), {os.getpid()})
        self.assertEqual(gone, [([child.pid], [])])

    def test_the_monitor_counts_gone_identities_and_treats_the_loss_as_progress_not_quiet(self):
        birth = "Tue Nov 10 12:30:00 2026"
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "run.log"
            log.touch()
            monitor = progress.Monitor({"seconds": 2, "action": "stop"}, log, None)
            monitor.live_paths = []
            readings = [{1: (birth, 1.0)}] * 3
            def fake(identities, unavailable=None, gone=None, proven=None):
                if len(identities) > 1 and gone is not None: gone([2], [])
                return {1: (birth, 1.0)}
            with patch.object(progress, "cpu", side_effect=fake):
                for moment in range(4):
                    with patch.object(progress.time, "monotonic", return_value=moment), \
                            patch.object(progress.time, "time", return_value=moment):
                        monitor.observe({1: birth, 2: birth})
            self.assertEqual(monitor.unobservable, 0)
            self.assertEqual(monitor.cpu_gone["samples"], 4)
            retained = json.loads(monitor.status.read_text())
            self.assertEqual(retained["cpuGoneIdentities"]["identities"], 4)
            self.assertEqual(retained["cpuGoneIdentities"]["last"]["missingPids"], [2])
            self.assertEqual(retained["cpuUnavailableSamples"], {})

    def test_real_ps_has_an_independent_positive_control(self):
        birth = processes.snapshot()[os.getpid()][2]
        found = progress.cpu({os.getpid(): " ".join(birth.split())})
        self.assertIsNotNone(found, "the host's real ps CPU observation must work")
        self.assertGreaterEqual(found[os.getpid()][1], 0)


@unittest.skipUnless(sys.platform == "darwin" and processes.kernel_locale(), "asks the macOS kernel")
class NativeCpuTests(unittest.TestCase):
    """One process at a time, asked of the kernel, reads as ps reads it, to the hundredth ps prints: ps counts with a
    call only root may make for most processes, and can print one hundredth more for the same process."""
    def child(self, program, **options):
        process = subprocess.Popen([sys.executable, "-I", "-S", "-c", program], **options)
        self.addCleanup(lambda: (process.kill(), process.wait()))
        return process

    def identity(self, pid):
        return " ".join(processes.snapshot()[pid][2].split())

    def by_ps(self, identities):
        with patch.object(progress, "native_readings", return_value=None):
            return progress.cpu(identities)

    def test_a_process_that_worked_and_one_that_is_idle_read_as_ps_reads_them(self):
        worked = self.child("import sys, time\nwhile time.process_time() < .3: pass\nprint(flush=True)\n"
                            "sys.stdin.read()", stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        idle = self.child("import sys\nprint(flush=True)\nsys.stdin.read()", stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE)
        for process in (worked, idle): process.stdout.readline()
        identities = {process.pid: self.identity(process.pid) for process in (worked, idle)}
        with patch.object(offload_host, "listing_output", side_effect=AssertionError("no listing is needed")):
            found = progress.cpu(identities)
        listed = self.by_ps(identities)
        for pid, (start, seconds) in found.items():
            self.assertEqual(listed[pid][0], start)
            self.assertAlmostEqual(listed[pid][1], seconds, delta=.0101)
        self.assertGreaterEqual(found[worked.pid][1], .29)
        for process in (worked, idle): process.stdin.close(), process.stdout.close()

    def test_a_zombie_has_no_time_as_in_ps(self):
        zombie = self.child("import time\nwhile time.process_time() < .3: pass")
        identities = {zombie.pid: self.identity(zombie.pid)}
        deadline = time.monotonic() + stretched(30)
        while progress.kernel_process(progress.native_libraries()[0], zombie.pid)[1] is False:
            self.assertLess(time.monotonic(), deadline, "the child did not end")
            time.sleep(.01)
        self.assertEqual(progress.cpu(identities), {zombie.pid: (identities[zombie.pid], 0.0)})
        self.assertEqual(self.by_ps(identities), {zombie.pid: (identities[zombie.pid], 0.0)})

    def test_a_setuid_process_is_listed_by_itself(self):
        # /bin/ps runs as root, whose time the kernel gives no other user; blocked on its full pipe, it stays.
        root = subprocess.Popen(["/bin/ps", "-axww", "-o", "pid=,args=,args=,args=,args="], stdout=subprocess.PIPE)
        self.addCleanup(lambda: root.communicate())
        own = os.getpid()
        identities = {pid: self.identity(pid) for pid in (root.pid, own)}
        self.assertEqual(progress.read_process(progress.native_libraries(), root.pid), (identities[root.pid], None))
        real, asked = offload_host.listing_output, []
        def listed(command, *args, **options):
            asked.append(command[-1])
            return real(command, *args, **options)
        with patch.object(offload_host, "listing_output", side_effect=listed):
            found = progress.cpu(identities)
        self.assertEqual(set(found), {root.pid, own})
        self.assertEqual(asked, [str(root.pid)])

    def test_a_process_that_ended_or_whose_pid_names_another_is_gone(self):
        ended = subprocess.Popen([sys.executable, "-I", "-S", "-c", "pass"])
        ended.wait()
        own, parent = os.getpid(), os.getppid()
        identities = {own: self.identity(own), ended.pid: "Tue Nov 10 12:30:00 2026",
                      parent: "Tue Nov 10 12:30:00 2026"}
        gone = []
        self.assertEqual(set(progress.cpu(identities, gone=lambda *found: gone.append(found))), {own})
        self.assertEqual(gone, [(sorted([ended.pid, parent]), [parent])])

    def test_a_reading_that_does_not_return_is_not_waited_for_and_is_not_started_again(self):
        release, reasons = threading.Event(), []
        own = os.getpid()
        identities = {own: self.identity(own)}
        def held(libraries, pid):
            release.wait()
            return None
        with patch.object(progress, "read_process", side_effect=held) as read, \
                patch.object(progress, "INTERVAL", .05), patch.object(progress, "_stuck", []):
            began = time.monotonic()
            for _attempt in range(3):
                self.assertIsNone(progress.cpu(identities, unavailable=lambda reason, _: reasons.append(reason)))
            self.assertLess(time.monotonic() - began, stretched(5))
            self.assertEqual(read.call_count, 1)
            release.set()
            progress._stuck[0].done.wait(stretched(30))
        self.assertEqual(reasons, ["process-read-timeout"] * 3)
        self.assertEqual(set(progress.cpu(identities)), {own})

    def test_a_kernel_that_cannot_be_asked_leaves_ps_to_list_them_all(self):
        own, parent = os.getpid(), os.getppid()
        identities = {own: self.identity(own), parent: self.identity(parent)}
        with patch.object(progress, "native_libraries", side_effect=progress.NativeUnavailable("none")), \
                patch.object(offload_host, "listing_output", side_effect=subprocess.TimeoutExpired("ps", 1)) as listed:
            self.assertIsNone(progress.cpu(identities))
        self.assertEqual(listed.call_args.args[0][-1], ",".join(map(str, sorted(identities))))


class MonitorTests(unittest.TestCase):
    def test_blocker_evidence_is_published_before_the_stop_and_named_in_the_report(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "run.log"
            log.touch()
            monitor = progress.Monitor({"seconds": 1, "action": "stop"}, log, None)
            monitor.root = 1
            blocker = "possible blockers outside the current tree: PID 3 (cat, parent 1), holding a lane pipe"
            with patch("queuekeeper.progress_wait.waiting_on", return_value=blocker) as diagnose, \
                    patch.object(progress, "cpu", return_value={1: ("born", 0)}), \
                    contextlib.redirect_stderr(StringIO()) as error:
                for moment in (0, 1):
                    with patch.object(progress.time, "monotonic", return_value=moment), \
                            patch.object(progress.time, "time", return_value=moment):
                        detail = monitor.observe({1: "born"})
                self.assertIn(blocker, detail)
                self.assertIn(blocker, error.getvalue())
                self.assertEqual(json.loads(monitor.status.read_text())["wait"], blocker)
            diagnose.assert_called_once_with({1: "born"}, 1)

    def test_the_1200_second_boundary_and_final_work_recheck_are_independent_of_real_time(self):
        # Exact value verification, not a claim that a physical 20-minute run occurred or
        # that this fixture value is calibrated for a production lane.
        for channel in ("cpu", "output"):
            with self.subTest(channel=channel), tempfile.TemporaryDirectory() as directory:
                log = Path(directory) / "run.log"
                log.touch()
                monitor = progress.Monitor({"seconds": 1200, "action": "stop", "primaryControl": True},
                                           log, Path(directory) / "progress.json")
                used = [0]
                def readings(identities, *, unavailable=None, **_options):
                    self.assertEqual(identities, {2: "worker-start"})
                    return {2: ("worker-start", used[0])}
                with patch.object(progress, "cpu", side_effect=readings), \
                        patch.object(monitor, "publish", return_value=True), \
                        contextlib.redirect_stderr(StringIO()):
                    for moment in range(1201):
                        with patch.object(progress.time, "monotonic", return_value=moment), \
                                patch.object(progress.time, "time", return_value=moment):
                            detail = monitor.observe({1: "controller-start", 2: "worker-start"}, excluded={1})
                        self.assertEqual(bool(detail), moment == 1200)
                    self.assertEqual(monitor.last["samples"], 1201)
                    self.assertEqual(monitor.last["unobservableSamples"], 0)
                    self.assertEqual(monitor.last["quietSeconds"], 1200)
                    if channel == "cpu": used[0] = 1
                    else: log.write_text("new work output")
                    with patch.object(progress.time, "monotonic", return_value=1200.5), \
                            patch.object(progress.time, "time", return_value=1200.5):
                        self.assertIsNone(monitor.observe({1: "controller-start", 2: "worker-start"},
                                                          excluded={1}, force=True))
                    self.assertEqual(monitor.last["quietSeconds"], 0)

    def test_report_default_and_explicit_stop_use_this_lanes_own_output_and_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            log, status, sibling = [Path(directory) / name for name in ("run.log", "progress.json", "sibling.log")]
            log.touch()
            readings = lambda ids, **_: {pid: (start, 0) for pid, start in ids.items()} if ids else None
            for action in (None, "stop"):
                settings = {"seconds": 2, **({"action": action} if action else {})}
                monitor = progress.Monitor(settings, log, status)
                with patch.object(progress, "cpu", side_effect=readings), contextlib.redirect_stderr(StringIO()) as error:
                    for moment in range(4):
                        sibling.write_text(str(moment))
                        with patch.object(progress.time, "monotonic", return_value=moment), \
                                patch.object(progress.time, "time", return_value=moment):
                            result = monitor.observe({1: "work", 2: "poller"}, excluded={2})
                        self.assertEqual(bool(result), action == "stop" and moment >= 2)
                self.assertEqual(error.getvalue().count("quiet lane:"), 1)
                recorded = json.loads(status.read_text())
                self.assertEqual(recorded["processes"], [{"pid": 1, "start": "work"}])
                self.assertEqual(recorded["wait"], "unknown")
                monitor.finish("exit-0")
                self.assertEqual(json.loads(status.read_text())["phase"], "ended")
            self.assertFalse(list(Path(directory).glob("*.tmp-*")))

    def samples(self, monitor, moments, used, supervisors):
        """The details observe gives at these moments, with used(moment) as each process's CPU seconds."""
        found = []
        with patch.object(progress, "cpu", side_effect=lambda ids, **_: {
                pid: (start, used(moment)[pid]) for pid, start in ids.items()}), \
                patch.object(progress, "process_name", side_effect=lambda pid: f"program-{pid}"), \
                contextlib.redirect_stderr(StringIO()):
            for moment in moments:
                with patch.object(progress.time, "monotonic", return_value=moment), \
                        patch.object(progress.time, "time", return_value=moment):
                    found.append(monitor.observe({1: "runner", 2: "work"}, supervisors=supervisors,
                                                 force=moment % 1 != 0))
        return found

    def test_a_supervisors_polling_is_not_progress_and_work_of_its_own_or_of_its_child_is(self):
        # CPU seconds per second of the runner (PID 1) and of its child (2), and the commands the runner supervises.
        for what, runner, work, supervised, stops in (
                ("polls, child suspended", .01, 0, 1, True),
                ("polls with four shards, child suspended", .12, 0, 4, True),
                ("polls, child computes", .01, 1, 1, False),
                ("works itself while it supervises", .5, 0, 1, False),
                ("supervises nothing, so any use counts", .01, 0, None, False)):
            with self.subTest(what), tempfile.TemporaryDirectory() as directory:
                log = Path(directory) / "run.log"
                log.touch()
                monitor = progress.Monitor({"seconds": 30, "action": "stop"}, log, None)
                found = self.samples(monitor, range(61), lambda moment: {1: moment * runner, 2: moment * work},
                                     {1: supervised} if supervised else {})
                self.assertEqual(any(found), stops, monitor.last["quietSeconds"])
                if stops: self.assertEqual(found.index(next(filter(None, found))), 30)

    def test_the_recheck_just_before_a_stop_does_not_count_one_tick_of_a_poll(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "run.log"
            log.touch()
            monitor = progress.Monitor({"seconds": 3, "action": "stop"}, log, None)
            found = self.samples(monitor, [0, 1, 2, 3, 3.001],
                                 lambda moment: {1: .01 if moment > 3 else 0, 2: 0}, {1: 1})
            self.assertTrue(found[-2])
            self.assertTrue(found[-1])

    def test_the_progress_record_names_what_last_counted(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "run.log"
            log.touch()
            status = Path(directory) / "progress.json"
            monitor = progress.Monitor({"seconds": 30, "action": "report"}, log, status)
            used = lambda moment: {1: moment * .01, 2: min(moment, 2)}
            self.samples(monitor, range(2), used, {1: 1})
            self.samples(monitor, range(2, 6), used, {1: 1})
            recorded = json.loads(status.read_text())
            self.assertEqual(recorded["lastProgress"], {
                "observedAt": 2, "log": None, "processCount": 1,
                "processes": [{"pid": 2, "start": "work", "name": "program-2", "change": "cpu"}]})
            self.assertEqual(recorded["processes"], [{"pid": 1, "start": "runner", "supervising": 1},
                                                     {"pid": 2, "start": "work"}])
            log.write_text("a line")
            self.samples(monitor, [6], used, {1: 1})
            last = json.loads(status.read_text())["lastProgress"]
            self.assertEqual((last["observedAt"], last["log"], last["processes"]), (6, str(log), []))

    def test_a_missing_log_cannot_trigger_a_stop_and_is_recorded_privately(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "missing.log"
            monitor = progress.Monitor({"seconds": 1, "action": "stop"}, log, None)
            with patch.object(progress, "cpu", return_value={1: ("birth", 0)}):
                for moment in range(4):
                    with patch.object(progress.time, "monotonic", return_value=moment), \
                            patch.object(progress.time, "time", return_value=moment):
                        self.assertIsNone(monitor.observe({1: "birth"}))
            self.assertEqual(monitor.last["state"], "unobservable")
            retained = json.loads(monitor.status.read_text())
            self.assertEqual(retained["logUnavailableSamples"], {"missing-log": 4})
            self.assertEqual(retained["lastLogUnavailable"]["reason"], "missing-log")
            self.assertIn(str(log), retained["lastLogUnavailable"]["error"])
            self.assertNotIn("lastLogUnavailable", monitor.last)

    def test_cpu_timing_and_failure_details_stay_in_the_retained_receipt(self):
        birth = "Tue Nov 10 12:30:00 2026"
        read = subprocess.CompletedProcess([], 0, f"123 {birth} 00:01.25\n", "")
        timeout = subprocess.TimeoutExpired("ps", 1, stderr=b"x" * 2048 + b"private tail")
        clock = [0]
        results = iter([(0.125, read), (0.0625, read), (0.75, timeout), (0.25, read)])

        def query(*_args, **_kwargs):
            elapsed, result = next(results)
            clock[0] += elapsed
            if isinstance(result, Exception):
                raise result
            return result

        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "run.log"
            log.touch()
            live = Path(directory) / "live.json"
            monitor = progress.Monitor({"seconds": 100, "action": "stop"}, log, None)
            monitor.live_paths = [live]
            with patch.object(offload_host, "listing_output", side_effect=query), \
                    patch.object(progress, "native_readings", return_value=None), \
                    patch.object(progress.time, "monotonic", side_effect=lambda: clock[0]), \
                    patch.object(lane_progress, "publish") as publish:
                for moment in range(4):
                    clock[0] = moment
                    with patch.object(progress.time, "time", return_value=moment):
                        identities = {123: birth, 124: birth} if moment in (1, 2) else {123: birth}
                        self.assertIsNone(monitor.observe(identities))
                monitor.finish("exit-0")
                for args in publish.call_args_list:
                    self.assertNotIn("cpuQueryTiming", args.args[0])
                    self.assertNotIn("cpuUnavailableSamples", args.args[0])
                    self.assertNotIn("lastCpuUnavailable", args.args[0])
            retained = json.loads(monitor.status.read_text())
            self.assertEqual(retained["cpuQueryTiming"], {"samples": 3, "totalSeconds": 0.4375, "maximumSeconds": 0.25})
            self.assertEqual(retained["cpuUnavailableSamples"], {"process-list-timeout": 1})
            self.assertEqual(retained["cpuGoneIdentities"]["samples"], 1)
            self.assertEqual(retained["samplingGapSamples"], 0)
            self.assertEqual(retained["unobservableSamples"], 1)
            self.assertEqual(retained["observedSeconds"], 1)
            evidence = retained["lastCpuUnavailable"]
            self.assertEqual(evidence["reason"], "process-list-timeout")
            self.assertEqual(evidence["elapsedSeconds"], 0.75)
            self.assertEqual(evidence["requested"], [{"pid": 123, "start": birth}, {"pid": 124, "start": birth}])
            self.assertEqual(evidence["stderr"], "x" * progress.DIAGNOSTIC_LIMIT + " [truncated]")

    def test_the_final_recheck_can_observe_progress_and_withdraw_a_stop(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "run.log"
            log.touch()
            monitor = progress.Monitor({"seconds": 1, "action": "stop"}, log, None)
            with patch.object(progress, "cpu", side_effect=[{1: ("birth", 0)}, {1: ("birth", 0)},
                                                            {1: ("birth", 1)}]), \
                    contextlib.redirect_stderr(StringIO()):
                for moment in (0, 1):
                    with patch.object(progress.time, "monotonic", return_value=moment), \
                            patch.object(progress.time, "time", return_value=moment):
                        detail = monitor.observe({1: "birth"})
                self.assertIsNotNone(detail)
                with patch.object(progress.time, "monotonic", return_value=1), \
                        patch.object(progress.time, "time", return_value=1):
                    self.assertIsNone(monitor.observe({1: "birth"}, force=True))
            self.assertEqual(monitor.last["state"], "observing")

    def test_a_failed_status_write_resets_the_quiet_interval_before_monitoring_resumes(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "run.log"
            log.touch()
            monitor = progress.Monitor({"seconds": 2, "action": "stop"}, log, None)
            monitor.live_paths = [Path(directory) / "live.json"]
            write = monitor.write

            def sometimes_unwritable():
                if progress.time.monotonic() == 1:
                    raise OSError("x" * 2048 + "private tail")
                write()

            with patch.object(progress, "cpu", return_value={1: ("birth", 0)}), \
                    patch.object(monitor, "write", side_effect=sometimes_unwritable), \
                    patch.object(lane_progress, "publish") as publish, \
                    contextlib.redirect_stderr(StringIO()) as error:
                for moment in range(5):
                    with patch.object(progress.time, "monotonic", return_value=moment), \
                            patch.object(progress.time, "time", return_value=moment):
                        detail = monitor.observe({1: "birth"})
                    self.assertEqual(bool(detail), moment == 4)
                self.assertEqual(monitor.last["quietSeconds"], 2)
                self.assertEqual(monitor.last["unobservableSamples"], 1)
                self.assertEqual(error.getvalue().count("progress observations unavailable"), 1)
                self.assertNotIn("private tail", error.getvalue())
                for call in publish.call_args_list:
                    self.assertNotIn("lastPublicationFailure", call.args[0])
                    self.assertNotIn("observationError", call.args[0])
            retained = json.loads(monitor.status.read_text())
            self.assertEqual(retained["publicationFailures"], 1)
            self.assertEqual(retained["lastPublicationFailure"], {
                "observedAt": 1, "error": "x" * progress.DIAGNOSTIC_LIMIT + " [truncated]"})

    def test_a_failed_live_mirror_is_retained_without_resetting_the_quiet_interval(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "run.log"
            log.touch()
            failed, working = (Path(directory) / name / "live.json" for name in ("failed", "working"))
            monitor = progress.Monitor({"seconds": 1, "action": "stop"}, log, None)
            monitor.live_paths = [failed, working]
            replace = Path.replace

            def replace_mirror(staged, target):
                if target == failed and progress.time.monotonic() == 0:
                    raise OSError("x" * progress.DIAGNOSTIC_LIMIT + "private tail")
                return replace(staged, target)

            with patch.object(progress, "cpu", return_value={1: ("birth", 0)}), \
                    patch.object(Path, "replace", replace_mirror), contextlib.redirect_stderr(StringIO()) as error:
                for moment in (0, 1):
                    with patch.object(progress.time, "monotonic", return_value=moment), \
                            patch.object(progress.time, "time", return_value=moment):
                        detail = monitor.observe({1: "birth"})
                    self.assertEqual(bool(detail), moment == 1)
                    self.assertTrue(working.is_file())
                    self.assertEqual(failed.is_file(), moment == 1)
                    self.assertFalse(failed.with_name("live.json.tmp").exists())
            retained = json.loads(monitor.status.read_text())
            self.assertEqual(retained["publicationFailures"], 0)
            self.assertEqual(retained["liveMirrorFailures"], 1)
            self.assertEqual(retained["lastLiveMirrorFailure"], {
                "observedAt": 0, "error": "x" * progress.DIAGNOSTIC_LIMIT + " [truncated]"})
            self.assertNotIn("private tail", error.getvalue())
            for path in (failed, working):
                live = json.loads(path.read_text())
                self.assertNotIn("liveMirrorFailures", live)
                self.assertNotIn("lastLiveMirrorFailure", live)


class CensusTimingTests(unittest.TestCase):
    """vocaro/queuekeeper#75: the census is timed on its own, apart from the CPU query and the observation interval."""

    def monitor(self, folder):
        log = Path(folder) / "run.log"
        log.touch()
        return progress.Monitor({"seconds": 100, "action": "report"}, log, None)

    def test_the_retained_receipt_counts_totals_and_keeps_the_slowest_few_by_path(self):
        with tempfile.TemporaryDirectory() as folder:
            monitor = self.monitor(folder)
            for wall in (0.002, 0.003, 63.0, 0.004, 1.5, 0.002, 0.001, 0.01):
                monitor.record_census({"wallSeconds": wall, "threadCpuSeconds": 0.001, "failed": False,
                                       "path": "kernel", "callSeconds": wall / 2, "processes": 700, "pids": [1, 2]})
            monitor.record_census({"wallSeconds": 0.2, "threadCpuSeconds": 0.0, "failed": True, "path": "ps",
                                   "fallback": "locale", "callSeconds": 0.1})
            monitor.last = {}
            monitor.write()
            retained = json.loads(monitor.status.read_text())["censusTiming"]
            self.assertEqual((retained["samples"], retained["failedSamples"], retained["slowSamples"]), (9, 1, 2))
            self.assertEqual(retained["maximumWallSeconds"], 63.0)
            self.assertAlmostEqual(retained["totalWallSeconds"], 64.722)
            self.assertAlmostEqual(retained["totalThreadCpuSeconds"], 0.008)
            self.assertEqual(retained["paths"]["kernel"]["samples"], 8)
            self.assertEqual(retained["paths"]["kernel"]["maximumWallSeconds"], 63.0)
            self.assertEqual(retained["paths"]["ps"], {"samples": 1, "totalWallSeconds": 0.2, "maximumWallSeconds": 0.2})
            slowest = retained["slowest"]
            self.assertEqual([row["wallSeconds"] for row in slowest], [63.0, 1.5, 0.2, 0.01, 0.004])
            self.assertEqual((slowest[0]["path"], slowest[0]["callSeconds"], slowest[0]["threadCpuSeconds"]), ("kernel", 31.5, 0.001))
            self.assertEqual(slowest[2]["fallback"], "locale")
            # Only scalars are kept: nothing names a process.
            self.assertTrue(all("pids" not in row for row in slowest))

    def test_the_census_timing_stays_out_of_the_live_copy(self):
        with tempfile.TemporaryDirectory() as folder:
            monitor = self.monitor(folder)
            monitor.record_census({"wallSeconds": 1.0, "threadCpuSeconds": 0.0, "failed": False, "path": "kernel"})
            with patch.object(progress, "cpu", return_value={1: ("born", 0)}):
                monitor.observe({1: "born"})
            self.assertNotIn("censusTiming", monitor.last)
            self.assertEqual(json.loads(monitor.status.read_text())["censusTiming"]["samples"], 1)

    def test_supervision_times_each_census_into_the_monitor(self):
        with tempfile.TemporaryDirectory() as folder:
            monitor = self.monitor(folder)
            processes.supervise([sys.executable, "-c", "import time; time.sleep(0.3)"], cwd=folder, progress=monitor,
                                timeout=host_isolation.stretched(60))
            census = monitor.census_timing
            self.assertGreater(census["samples"], 0)
            self.assertEqual(sum(row["samples"] for row in census["paths"].values()), census["samples"])
            self.assertLessEqual(len(census["slowest"]), progress.CENSUS_SLOWEST)


class RecheckTests(unittest.TestCase):
    """The look just before a stop follows the monitor's own inspection, which is not a gap in observation."""

    def reach(self, directory, change=None, *, took=20, supervisors=None, used=0.0, wall=None):
        """What the recheck says when it comes `took` seconds after the observation that reached a 3 s bound, with
        change(state) made in between. used is the CPU the first process used in between, and wall the seconds the
        wall clock moved, where that differs from took."""
        log, report = Path(directory) / "run.log", Path(directory) / "tests.log"
        log.touch()
        report.touch()
        monitor = progress.Monitor({"seconds": 3, "action": "stop"}, log, None)
        monitor.live_paths = []
        state = {"readings": {1: ("born", 0.0), 2: ("born", 0.0)}, "log": log, "report": report}
        with patch.object(progress, "cpu", side_effect=lambda ids, **_: state["readings"]), \
                patch.object(progress, "process_name", return_value="work"), contextlib.redirect_stderr(StringIO()):
            def look(moment, clock, **options):
                with patch.object(progress.time, "monotonic", return_value=moment), \
                        patch.object(progress.time, "time", return_value=clock):
                    return monitor.observe({1: "born", 2: "born"}, supervisors=supervisors,
                                           outputs=(str(report),), **options)
            self.assertEqual([bool(look(moment, 1000 + moment)) for moment in range(4)], [False, False, False, True])
            state["readings"] = {**state["readings"], 1: ("born", used)}
            if change: change(state)
            said = look(3 + took, 1003 + (took if wall is None else wall), recheck=True)
        return said, monitor

    def test_an_unchanged_lane_is_stopped_however_long_the_inspection_took(self):
        with tempfile.TemporaryDirectory() as directory:
            said, monitor = self.reach(directory)
            self.assertIsNotNone(said)
            self.assertEqual(monitor.sampling_gaps, 0)

    def test_any_difference_after_the_inspection_calls_the_stop_off(self):
        def gone(state): state["readings"] = {1: ("born", 0.0)}
        def born(state): state["readings"] = {**state["readings"], 3: ("born", 0.0)}
        def reused(state): state["readings"] = {**state["readings"], 2: ("later", 0.0)}
        def worked(state): state["readings"] = {**state["readings"], 2: ("born", 0.01)}
        def logged(state): state["log"].write_text("output")
        def reported(state): state["report"].write_text("a test result")
        def unreadable(state): state["readings"] = None
        def unlogged(state): state["log"].unlink()
        for change in (gone, born, reused, worked, logged, reported, unreadable, unlogged):
            with self.subTest(change.__name__), tempfile.TemporaryDirectory() as directory:
                self.assertIsNone(self.reach(directory, change)[0])

    def test_sleep_and_a_clock_set_back_call_the_stop_off(self):
        for what, wall in (("the Mac slept", 600), ("the wall clock was set back", -5),
                           ("the wall clock was set back less than the inspection took", 10)):
            with self.subTest(what), tempfile.TemporaryDirectory() as directory:
                said, monitor = self.reach(directory, wall=wall)
                self.assertIsNone(said)
                self.assertEqual(monitor.sampling_gaps, 1)

    def test_a_supervisors_work_is_not_hidden_in_a_long_inspection(self):
        # 15% of a core for at most 10 s is let past as polling: a 1% poll over 20 s is, 2 s of work over 100 s is not.
        for took, used, stops in ((20, .2, True), (100, 1.4, True), (100, 2.0, False)):
            with self.subTest(took=took, used=used), tempfile.TemporaryDirectory() as directory:
                said, _monitor = self.reach(directory, took=took, used=used, supervisors={1: 1})
                self.assertEqual(said is not None, stops)

    def test_a_recheck_that_follows_no_reached_bound_still_counts_a_late_sample_as_a_gap(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "run.log"
            log.touch()
            monitor = progress.Monitor({"seconds": 30, "action": "stop"}, log, None)
            with patch.object(progress, "cpu", return_value={1: ("born", 0)}):
                for moment in (0, 10):
                    with patch.object(progress.time, "monotonic", return_value=moment), \
                            patch.object(progress.time, "time", return_value=moment):
                        monitor.observe({1: "born"}, recheck=True)
            self.assertEqual(monitor.sampling_gaps, 1)

    def test_blockers_are_inspected_once_for_a_lane_that_has_not_changed(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "run.log"
            log.touch()
            monitor = progress.Monitor({"seconds": 2, "action": "report"}, log, None)
            monitor.root = 1
            with patch("queuekeeper.progress_wait.waiting_on", return_value="unknown") as inspect, \
                    patch.object(progress, "cpu", return_value={1: ("born", 0)}), contextlib.redirect_stderr(StringIO()):
                for moment in (0, 1, 2, 9, 10, 11, 12):
                    with patch.object(progress.time, "monotonic", return_value=moment), \
                            patch.object(progress.time, "time", return_value=moment):
                        monitor.observe({1: "born"})
                self.assertEqual(inspect.call_count, 1)
                log.write_text("output")
                for moment in (13, 14, 15):
                    with patch.object(progress.time, "monotonic", return_value=moment), \
                            patch.object(progress.time, "time", return_value=moment):
                        monitor.observe({1: "born"})
                self.assertEqual(inspect.call_count, 2)

    def test_a_slow_blocker_inspection_does_not_keep_a_hung_command_running(self):
        def slow(_identities, _root):
            time.sleep(3.5)  # past the three intervals a late sample is allowed
            return "unknown"
        readings = lambda ids, **_: {pid: (start, 0) for pid, start in ids.items()} if ids else None
        with tempfile.TemporaryDirectory() as folder, \
                patch("queuekeeper.progress_wait.waiting_on", side_effect=slow) as inspect, \
                patch.object(progress, "cpu", side_effect=readings), contextlib.redirect_stderr(StringIO()), \
                self.assertRaises(processes.Stalled):
            processes.run([sys.executable, "-c", "import time; time.sleep(600)"], cwd=folder,
                          log_path=Path(folder) / "run.log", timeout=stretched(20),
                          stall={"seconds": 1, "action": "stop", "reason": "fixture's deliberate idle sleep"})
        inspect.assert_called_once()


class LaneTests(unittest.TestCase):
    def test_a_worker_born_during_blocker_inspection_withdraws_the_default_stop(self):
        worker = ("import pathlib, sys, time\nhere = pathlib.Path(sys.argv[1])\n"
                  "while not (here / 'finish').exists(): time.sleep(.01)\n")
        script = ("import pathlib, subprocess, sys, time\nhere = pathlib.Path(sys.argv[1])\n"
                  "while not (here / 'spawn').exists(): time.sleep(.01)\n"
                  f"worker = subprocess.Popen([sys.executable, '-c', {worker!r}, str(here)])\n"
                  "(here / 'worker.tmp').write_text(str(worker.pid))\n"
                  "(here / 'worker.tmp').replace(here / 'worker')\nworker.wait()\n")
        with tempfile.TemporaryDirectory() as folder:
            here = Path(folder)
            def inspect(_identities, _root):
                (here / "spawn").touch()
                deadline = time.monotonic() + stretched(30)
                while not (here / "worker").exists():
                    self.assertLess(time.monotonic(), deadline, "new worker did not start")
                    time.sleep(.01)
                return "unknown"
            def readings(identities, **_options):
                if (here / "worker").exists() and int((here / "worker").read_text()) in identities:
                    (here / "finish").touch()
                return {pid: (start, 0) for pid, start in identities.items()}
            with patch.object(offload_host, "past_holds", return_value={"test gate": [.7] * 5}), \
                    patch("queuekeeper.progress_wait.waiting_on", side_effect=inspect), \
                    patch.object(progress, "cpu", side_effect=readings), contextlib.redirect_stderr(StringIO()):
                status = processes.run([sys.executable, "-c", script, folder], cwd=folder,
                                       log_path=here / "run.log", timeout=stretched(30),
                                       stall=progress.policy({}, "test gate"))
            self.assertEqual(status, 0)
            self.assertTrue((here / "finish").exists(), "the final census must observe the new worker before stopping")

    def test_default_stops_a_gate_with_history_in_direct_group_and_pre_push_runs(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(Path(folder) / "slots")}):
            root = Path(folder)
            lane = {"command": [sys.executable, "-c", "import time; time.sleep(60)"],
                    "timeout": round(stretched(30))}
            configuration = {"schemaVersion": 1, "name": "history-test", "lanes": {
                "gate": lane, "both": {"parallel": ["gate"]}}}
            (root / "queuekeeper.json").write_text(json.dumps(configuration))
            # Real journal selection, including the fact that another label's holds do not qualify.
            history = Path(os.environ["HEAVY_SLOT_DIR"]) / "admissions.jsonl"
            history.parent.mkdir(parents=True, exist_ok=True)
            def holds(label):
                history.write_text("".join(json.dumps({"event": "ended", "outcome": "released", "held": .7,
                                                      "label": label}) + "\n" for _ in range(5)))
            holds("history-test gate")
            readings = lambda ids, **_: {pid: (start, 0) for pid, start in ids.items()} if ids else None
            def run(_root, name): return cli.main(["--project", folder, "run", "--here", name])
            with patch.object(progress, "cpu", side_effect=readings), patch.object(cli, "source_identity", return_value={}), \
                    contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()) as error:
                for name in ("gate", "both"):
                    self.assertEqual(run(root, name), lane_results.UNMEASURED, error.getvalue())
                direct = json.loads((root / ".build/queuekeeper/gate/source.json").read_text())
                grouped = json.loads((root / ".build/queuekeeper/both/source.json").read_text())
                self.assertEqual(direct["stall"]["run"]["state"], "Stalled")
                self.assertEqual(grouped["lanes"]["gate"]["stall"]["state"], "Stalled")
                self.assertEqual(list((root / ".build/queuekeeper/both/results/gate").iterdir()), [])
                # Most group members never take a separate admission. Group-only history qualifies too.
                holds("history-test both")
                self.assertEqual(run(root, "both"), lane_results.UNMEASURED, error.getvalue())
                holds("history-test gate")
                with patch.object(pre_push, "pushed", return_value=(["tip"], ["code.py"])):
                    self.assertEqual(pre_push.main(root, configuration, [], StringIO(""), environ={}, run=run),
                                     lane_results.UNMEASURED, error.getvalue())
                configuration["lanes"]["gate"] = {**lane, "compileFirst": lane["command"],
                                                   "command": [sys.executable, "-c", "print('Ran 1 test')"]}
                (root / "queuekeeper.json").write_text(json.dumps(configuration))
                self.assertEqual(run(root, "gate"), lane_results.UNMEASURED, error.getvalue())
            self.assertIn("past released holds", error.getvalue())
            self.assertIn("BLOCKED: gate was unmeasured", error.getvalue())
            self.assertEqual(json.loads((root / ".build/queuekeeper/gate/source.json").read_text())["outcome"], "unmeasured")
            self.assertEqual(json.loads((root / ".build/queuekeeper/gate/compile.progress.json").read_text())["state"],
                             "Stalled")
            receipt = json.loads((root / ".build/queuekeeper/gate/source.json").read_text())
            self.assertEqual(receipt["stall"]["compile"]["state"], "Stalled")
            self.assertEqual(list((root / ".build/queuekeeper/gate/results").iterdir()), [])
            self.assertNotIn("Ran 1 test", (root / ".build/queuekeeper/gate/run.log").read_text())

    def test_an_unwritable_observation_does_not_stop_the_command_or_change_its_result(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            release = root / "release"
            script = ("from pathlib import Path\nimport sys,time\n"
                      "print('ready',flush=True)\n"
                      "while not Path(sys.argv[1]).exists(): time.sleep(.01)\nprint('done',flush=True)")
            def unavailable():
                release.touch()
                raise OSError("status unavailable")
            for action in ("report", "stop"):
                release.unlink(missing_ok=True)
                with self.subTest(action=action), patch.object(progress.Monitor, "write", side_effect=unavailable), \
                        contextlib.redirect_stderr(StringIO()) as error:
                    status = processes.run([sys.executable, "-c", script, str(release)], cwd=root,
                        log_path=root / "run.log", timeout=stretched(30), stall={"seconds": 1, "action": action})
                    self.assertEqual(status, 0)
                    self.assertIn("done", (root / "run.log").read_text())
                    self.assertIn("progress observations unavailable", error.getvalue())

    def test_stall_settings_need_a_leaf_and_explicit_measured_stop_reason(self):
        def parsed(settings, **options):
            return config.parse(json.dumps({"schemaVersion": 1, "name": "test", "lanes": {
                "test": {"command": ["true"], "stall": settings, **options}}}))
        self.assertEqual(parsed({"seconds": 10})["lanes"]["test"]["stall"], {"seconds": 10})
        parsed({"seconds": 10, "action": "stop", "reason": "measured healthy quiet intervals"})
        for declared in (True, False):
            self.assertIs(parsed({"seconds": 10, "primaryControl": declared})["lanes"]["test"]["stall"]["primaryControl"], declared)
        for settings in ({}, {"seconds": 0}, {"seconds": True}, {"seconds": 1, "extra": 0},
                         {"seconds": 1, "action": "ignore"}, {"seconds": 1, "action": "stop"},
                         {"seconds": 1, "action": "stop", "reason": " "}):
            with self.subTest(settings=settings), self.assertRaises(ValueError): parsed(settings)
        for invalid in (None, 0, 1, "true", [], {}):
            with self.subTest(primaryControl=invalid), self.assertRaisesRegex(ValueError, "primaryControl must be a boolean"):
                parsed({"seconds": 10, "primaryControl": invalid})
        with self.assertRaises(ValueError): parsed({"seconds": 1}, resource="self")

    def test_direct_and_group_stalls_are_unmeasured_and_a_sibling_keeps_its_verdict(self):
        # Fixed: the one-second quiet interval is the behavior under test. CPU readings are
        # deterministic so scheduler load cannot turn a quiet helper into an unobservable sample.
        settings = {"seconds": 1, "action": "stop", "reason": "fixture's deliberate idle sleep"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hung = {"command": [sys.executable, "-c", "import time; time.sleep(60)"],
                    "timeout": round(stretched(30)), "stall": settings}
            quick = {"command": [sys.executable, "-c", "print('Ran 1 test')"]}
            (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "test", "lanes": {
                "hung": hung, "quick": quick, "both": {"parallel": ["hung", "quick"]}}}))
            readings = lambda ids, **_: {pid: (start, 0) for pid, start in ids.items()} if ids else None
            with patch.object(progress, "cpu", side_effect=readings), patch.object(cli, "source_identity", return_value={}), \
                    contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()) as error:
                for lane in ("hung", "both"):
                    self.assertEqual(cli.main(["--project", directory, "run", "--here", lane]), lane_results.UNMEASURED,
                                     error.getvalue())
            direct = json.loads((root / ".build/queuekeeper/hung/source.json").read_text())
            self.assertEqual(direct["outcome"], "unmeasured")
            self.assertIn("stalled", direct["error"])
            members = json.loads((root / ".build/queuekeeper/both/source.json").read_text())["lanes"]
            self.assertEqual(members["hung"]["outcome"], "unmeasured")
            self.assertEqual(members["quick"]["outcome"], "passed")
            self.assertEqual(resources.ending(processes.Stalled), "timed-out")
            self.assertEqual(resources.guard_owners(os.environ), set(), "confirmed cleanup must release the admission")
            for path in ("hung/results/progress.json", "both/results/hung/progress.json"):
                self.assertEqual(json.loads((root / ".build/queuekeeper" / path).read_text())["state"], "Stalled")

    def test_report_only_quiet_work_and_work_with_output_complete_normally(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # The quiet bound is stretched by the host's load, as a stall bound is (#128). The second script must
            # print again within it, and the monitor counts quiet from its first sample, so a child that a
            # loaded host starts slowly (the gate once saw 3.2 s without output) must not outrun a fixed
            # one-second bound (#529). The scripts run to a multiple of the bound, so each still outlasts it
            # whatever the stretch, and the second prints every 0.4 s, which only a shorter bound would outpace.
            bound = stretched(1)
            settings = {"seconds": bound}
            laps = int(bound / 0.4) + 6
            # Both run past the bound under test. The second emits output repeatedly;
            # explicit stop would expose an output probe that accidentally watched another file.
            scripts = [(f"import time; time.sleep({bound * 2}); print('done')", settings),
                       (f"import time\nfor i in range({laps}): print(i, flush=True); time.sleep(.4)",
                        {**settings, "action": "stop"})]
            readings = lambda ids, **_: {pid: (start, 0) for pid, start in ids.items()} if ids else None
            with patch.object(progress, "cpu", side_effect=readings), contextlib.redirect_stderr(StringIO()):
                for script, settings in scripts:
                    self.assertEqual(processes.run([sys.executable, "-c", script], cwd=root, log_path=root / "run.log",
                                                   timeout=stretched(30), stall=settings), 0)
                    self.assertEqual(json.loads((root / "run.progress.json").read_text())["state"], "exit-0")
