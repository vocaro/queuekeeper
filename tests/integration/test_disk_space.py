"""A lane that fills the disk waits for free space before it starts, and a run that the disk runs short under ends
promptly as unmeasured, the host's fault, rather than hanging or failing the commits (vocaro/queuekeeper#162). No test
fills a disk: each fakes the volume's reading (disk.volume_usage) or the error a full disk gives (errno ENOSPC)."""
import contextlib
import errno
from io import StringIO
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import cli, config, disk, lane_results, lane_wait, processes, resources
import host_isolation
from host_isolation import stretched

GIB = disk.GIB


def reading(free_gib):
    """A volume's (total, used, free) bytes with free_gib GiB free."""
    return 1000 * GIB, 1000 * GIB - int(free_gib * GIB), int(free_gib * GIB)


class FloorTests(unittest.TestCase):
    def test_a_volume_below_the_floor_is_short_and_says_how_much_it_has_and_the_floor(self):
        with patch.dict(os.environ, {"QUEUEKEEPER_START_FREE_GB": "30"}), \
                patch.object(disk, "volume_usage", return_value=reading(7)):
            short = disk.short_of_space(disk.START_FREE, (tempfile.gettempdir(),))
        self.assertIn("has 7.0 GiB free, below QUEUEKEEPER_START_FREE_GB=30 GiB (set in the environment)", short)
        self.assertIn("qk disk --delete", short)
        # Negative controls: enough space, a floor of 0, and a reading that cannot be taken stop nothing.
        with patch.dict(os.environ, {"QUEUEKEEPER_START_FREE_GB": "30"}), \
                patch.object(disk, "volume_usage", return_value=reading(31)):
            self.assertIsNone(disk.short_of_space(disk.START_FREE, (tempfile.gettempdir(),)))
        with patch.dict(os.environ, {"QUEUEKEEPER_START_FREE_GB": "0"}), \
                patch.object(disk, "volume_usage", return_value=reading(0)):
            self.assertIsNone(disk.short_of_space(disk.START_FREE, (tempfile.gettempdir(),)))
        with patch.dict(os.environ, {"QUEUEKEEPER_START_FREE_GB": "30"}), \
                patch.object(disk, "volume_usage", return_value=None):
            self.assertIsNone(disk.short_of_space(disk.START_FREE, (tempfile.gettempdir(),)))

    def test_each_floor_has_a_default_and_refuses_a_value_that_is_no_number(self):
        with patch.dict(os.environ):
            for variable, _default in (disk.START_FREE, disk.RUN_FREE): os.environ.pop(variable, None)
            self.assertEqual(disk.free_floor(disk.START_FREE), (20.0, "QUEUEKEEPER_START_FREE_GB", "the default"))
            self.assertEqual(disk.free_floor(disk.RUN_FREE), (2.0, "QUEUEKEEPER_RUN_FREE_GB", "the default"))
            for value in ("x", "-1", "nan"):
                with self.subTest(value=value):
                    os.environ["QUEUEKEEPER_RUN_FREE_GB"] = value
                    with self.assertRaisesRegex(ValueError, f"QUEUEKEEPER_RUN_FREE_GB={value} is not a number"):
                        disk.free_floor(disk.RUN_FREE)


    def test_the_environment_overrides_a_configured_floor_which_overrides_the_default(self):
        """vocaro/queuekeeper#288: one host-wide floor of 30 GiB kept a Unity lane that writes little waiting over an
        hour; a project's settings now give its own, which the variable still overrides."""
        configured = (12, "lanes.timed.disk.startFreeGB in queuekeeper.json")
        with patch.dict(os.environ):
            os.environ.pop("QUEUEKEEPER_START_FREE_GB", None)
            self.assertEqual(disk.free_floor(disk.START_FREE, configured),
                             (12.0, "QUEUEKEEPER_START_FREE_GB", configured[1]))
            with patch.object(disk, "volume_usage", return_value=reading(11)):
                short = disk.short_of_space(disk.START_FREE, (tempfile.gettempdir(),), configured)
            self.assertIn("has 11.0 GiB free, below 12 GiB (lanes.timed.disk.startFreeGB in queuekeeper.json; "
                          "QUEUEKEEPER_START_FREE_GB overrides it)", short)
            # Negative controls: the default alone lets 25 GiB through, and a configured floor of 0 lets 11 through.
            with patch.object(disk, "volume_usage", return_value=reading(25)):
                self.assertIsNone(disk.short_of_space(disk.START_FREE, (tempfile.gettempdir(),)))
            with patch.object(disk, "volume_usage", return_value=reading(11)):
                self.assertIsNone(disk.short_of_space(disk.START_FREE, (tempfile.gettempdir(),), (0, "zero")))
            os.environ["QUEUEKEEPER_START_FREE_GB"] = "5"
            self.assertEqual(disk.free_floor(disk.START_FREE, configured),
                             (5.0, "QUEUEKEEPER_START_FREE_GB", "set in the environment"))


class ConfiguredFloorTests(unittest.TestCase):
    """The project's and each lane's "disk": {"startFreeGB": N} in queuekeeper.json (vocaro/queuekeeper#288)."""

    def load(self, **settings):
        source = {"schemaVersion": 1, "name": "Space", "lanes": {"gate": {"command": ["true"]}}, **settings}
        return config.parse(json.dumps(source))

    def test_a_lane_floor_comes_before_the_project_floor_which_comes_before_none(self):
        lanes = {"gate": {"command": ["true"], "wholeHost": True},
                 "timed": {"command": ["true"], "resource": "exclusive", "disk": {"startFreeGB": 12.5}},
                 "both": {"parallel": ["gate", "timed"], "resource": "exclusive",
                          "disk": {"startFreeGB": 0}}}
        loaded = self.load(disk={"startFreeGB": 30}, lanes=lanes)
        self.assertEqual(config.start_free(loaded, "timed"), (12.5, "lanes.timed.disk.startFreeGB in queuekeeper.json"))
        self.assertEqual(config.start_free(loaded, "both"), (0, "lanes.both.disk.startFreeGB in queuekeeper.json"))
        self.assertEqual(config.start_free(loaded, "gate"), (30, "disk.startFreeGB in queuekeeper.json"))
        self.assertIsNone(config.start_free(self.load(lanes=lanes), "gate"))
        self.assertIsNone(config.start_free(self.load(disk={}), "gate"))

    def test_a_floor_that_is_no_number_at_or_above_0_or_an_unknown_key_is_refused(self):
        for value in (-1, "12", True, None):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, r"^disk\.startFreeGB must be a number"):
                    self.load(disk={"startFreeGB": value})
                with self.assertRaisesRegex(ValueError, r"^gate\.disk\.startFreeGB must be a number"):
                    self.load(lanes={"gate": {"command": ["true"], "disk": {"startFreeGB": value}}})
        with self.assertRaisesRegex(ValueError, "disk takes only startFreeGB"): self.load(disk={"runFreeGB": 2})
        with self.assertRaisesRegex(ValueError, "disk takes only startFreeGB"): self.load(disk=12)
        with self.assertRaisesRegex(ValueError, r"^group\.disk takes only startFreeGB"):
            self.load(lanes={"gate": {"command": ["true"]}, "group": {"parallel": ["gate"], "disk": {"free": 1}}})

    def test_doctor_reports_the_floor_in_force_and_where_it_comes_from(self):
        loaded = self.load(disk={"startFreeGB": 30}, lanes={
            "gate": {"command": ["true"], "wholeHost": True},
            "timed": {"command": ["true"], "resource": "exclusive", "disk": {"startFreeGB": 12}},
            "unit": {"command": ["true"]}, "own": {"command": ["true"], "resource": "self"}})
        with patch.dict(os.environ):
            os.environ.pop("QUEUEKEEPER_START_FREE_GB", None)
            self.assertEqual(cli.start_floors(loaded), {
                "gib": 30.0, "from": "disk.startFreeGB in queuekeeper.json",
                "lanes": {"gate": {"gib": 30.0, "from": "disk.startFreeGB in queuekeeper.json"},
                          "timed": {"gib": 12.0, "from": "lanes.timed.disk.startFreeGB in queuekeeper.json"}}})
            self.assertEqual(cli.start_floors(self.load())["gib"], 20.0)
            self.assertEqual(cli.start_floors(self.load())["from"], "the default")
            os.environ["QUEUEKEEPER_START_FREE_GB"] = "4"
            self.assertEqual(cli.start_floors(loaded)["lanes"]["timed"], {"gib": 4.0, "from": "QUEUEKEEPER_START_FREE_GB"})
            os.environ["QUEUEKEEPER_START_FREE_GB"] = "x"
            self.assertIn("is not a number", cli.start_floors(loaded)["error"])


class ReclaimTests(unittest.TestCase):
    """Under QUEUEKEEPER_DISK_LOW_GB, a lane that fills the disk runs `qk disk --delete` on its Mac before it reads its
    start floor, and a refusal says what the reclaim did (cli.space_reclaimed). It frees stale files before a
    disk-filling lane; it is not a remedy for swap growth from booted simulators."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        patcher = patch.object(cli, "reclaimed_at", None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def admit(self, readings, reclaim, low="50", start="30", seconds=0):
        """The admission or status of a whole-host gate with the data volume reading each of readings in turn (the
        last from then on), the reclaim faked by reclaim, and what it said."""
        readings = list(readings)
        def usage(path=disk.DATA_VOLUME):
            return reading(readings.pop(0) if len(readings) > 1 else readings[0])
        with patch.dict(os.environ, {"QUEUEKEEPER_DISK_LOW_GB": low, "QUEUEKEEPER_START_FREE_GB": start,
                                     "HEAVY_SLOT_DIR": str(self.root / "slots"),
                                     "QUEUEKEEPER_GATE_LOCK_FILE": str(self.root / "gate")}), \
                patch.object(cli, "SPACE_POLL", 0.01), patch.object(disk, "volume_usage", side_effect=usage), \
                patch.object(disk, "reclaim", reclaim), contextlib.ExitStack() as stack, \
                patch("sys.stderr", new_callable=StringIO) as said:
            admission = cli.admitted_here(stack, "gate", "Reclaim gate", seconds, whole_host=True,
                                          space=(disk.DATA_VOLUME, str(self.root)))
            return admission, said.getvalue()

    def test_low_space_is_reclaimed_before_the_gate_starts(self):
        reclaim = Mock(return_value=None)
        admission, said = self.admit([40, 70], reclaim, seconds=stretched(30))
        self.assertIsInstance(admission, resources.Admission, said)
        reclaim.assert_called_once()
        self.assertEqual(reclaim.call_args.args[0], str(self.root))
        self.assertIn("before gate", reclaim.call_args.args[1])
        self.assertIn("has 40.0 GiB free, below QUEUEKEEPER_DISK_LOW_GB=50 GiB (set in the environment); running "
                      "`qk disk --delete` before it starts", said)
        self.assertIn("`qk disk --delete` ran first and left 70.0 GiB free, from 40.0 GiB", said)
        self.assertNotIn(lane_results.SHORT_OF_SPACE, said)

    def test_enough_space_runs_no_reclaim(self):
        reclaim = Mock(return_value=None)
        admission, said = self.admit([60], reclaim, seconds=stretched(30))
        self.assertIsInstance(admission, resources.Admission, said)
        reclaim.assert_not_called()
        self.assertNotIn("qk disk --delete", said)
        # A low floor of 0 turns the reclaim off, however little is free; the start floor still holds the gate.
        admission, said = self.admit([5], reclaim, low="0")
        self.assertEqual(admission, resources.BUSY)
        reclaim.assert_not_called()
        self.assertIn(lane_results.SHORT_OF_SPACE, said)
        self.assertNotIn("ran first", said)

    def test_a_reclaim_that_frees_too_little_refuses_the_gate_and_says_so(self):
        reclaim = Mock(return_value=None)
        admission, said = self.admit([5, 8], reclaim)
        self.assertEqual(admission, resources.BUSY)
        reclaim.assert_called_once()
        self.assertIn("gate not run on this Mac", said)
        refusal = said.split("gate not run on this Mac (", 1)[1]
        self.assertIn(lane_results.SHORT_OF_SPACE, refusal)
        self.assertIn("has 8.0 GiB free, below QUEUEKEEPER_START_FREE_GB=30 GiB", refusal)
        self.assertIn("`qk disk --delete` ran first and left 8.0 GiB free, from 5.0 GiB", refusal)

    def test_a_reclaim_that_fails_refuses_the_gate_and_says_why(self):
        reclaim = Mock(return_value="it exited 2: queuekeeper disk: lsof failed")
        admission, said = self.admit([5], reclaim)
        self.assertEqual(admission, resources.BUSY)
        refusal = said.split("gate not run on this Mac (", 1)[1]
        self.assertIn("`qk disk --delete` ran first and failed (it exited 2: queuekeeper disk: lsof failed), leaving "
                      "5.0 GiB free", refusal)
        # A failed reclaim whose space is still above the start floor lets the gate start.
        reclaim = Mock(return_value="it exited 2: boom")
        with patch.object(cli, "reclaimed_at", None):
            admission, said = self.admit([40], reclaim, seconds=stretched(30))
        self.assertIsInstance(admission, resources.Admission, said)

    def test_a_reclaim_runs_at_most_once_in_its_interval(self):
        reclaim = Mock(return_value=None)
        self.admit([5], reclaim)
        self.admit([5], reclaim)
        self.assertEqual(reclaim.call_count, 1)
        with patch.object(cli, "reclaimed_at", time.monotonic() - cli.RECLAIM_EVERY - 1):
            self.admit([5], reclaim)
        self.assertEqual(reclaim.call_count, 2)

    def test_a_low_floor_that_is_no_number_is_refused(self):
        with patch.dict(os.environ, {"QUEUEKEEPER_DISK_LOW_GB": "x"}):
            with self.assertRaisesRegex(ValueError, "QUEUEKEEPER_DISK_LOW_GB=x is not a number"):
                cli.space_reclaimed("gate", (disk.DATA_VOLUME,))

    def test_the_reclaim_runs_qk_disk_delete_for_the_project_and_reports_a_failure(self):
        run = Mock(return_value=Mock(returncode=0, stdout="Removed 3 items.\n", stderr=""))
        self.assertIsNone(disk.reclaim(self.root, "queuekeeper, before gate", run=run))
        command = run.call_args.args[0]
        self.assertEqual(command[-6:], ["--project", str(self.root.resolve()), "disk", "--delete", "--yes",
                                        "queuekeeper, before gate"])
        run = Mock(return_value=Mock(returncode=2, stdout="Listing\n", stderr="queuekeeper disk: lsof failed\n"))
        self.assertEqual(disk.reclaim(self.root, "who", run=run), "it exited 2: queuekeeper disk: lsof failed")
        run = Mock(side_effect=cli.subprocess.TimeoutExpired("qk", 1))
        self.assertIn("it could not run", disk.reclaim(self.root, "who", run=run))


class SupervisionTests(unittest.TestCase):
    def test_a_disk_that_runs_short_stops_the_command_and_the_run_is_out_of_space(self):
        """On 2026-11-14 a gate that ran out of space hung for about 90 minutes instead of ending."""
        child = Mock(pid=100, returncode=None)
        child.poll.side_effect = lambda: child.returncode
        running = {child.pid: (os.getpid(), child.pid, "start")}
        room = Mock(side_effect=[None, "the volume is full"])
        clock = Mock(wraps=time)
        clock.monotonic.return_value = 0
        clock.sleep.return_value = None

        def stop_child(_group, signum):
            child.returncode = -signum

        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(StringIO()) as said:
            with patch.object(processes, "SPACE_POLL", 0), patch.object(processes, "time", clock), \
                    patch.object(processes.subprocess, "Popen", return_value=child), \
                    patch.object(processes, "snapshot", side_effect=[running, running, {}]), \
                    patch.object(processes.os, "killpg", side_effect=stop_child) as sent, \
                    self.assertRaises(processes.OutOfSpace) as raised:
                processes.run(["work"], cwd=directory, log_path=Path(directory) / "run.log", space=room)
            sent.assert_called_once_with(child.pid, signal.SIGTERM)
            self.assertEqual(room.call_count, 2)
            # A timeout's kind: unmeasured, not failed.
            self.assertIsInstance(raised.exception, processes.TimedOut)
            self.assertIn("the disk ran short of space", str(raised.exception))
            self.assertIn("supervise: out of disk space: the volume is full; sending SIGTERM", said.getvalue())
            self.assertIn("supervise: out of disk space", (Path(directory) / "run.log").read_text())
            # Negative control: a disk with room changes nothing.
            self.assertEqual(processes.run([sys.executable, "-c", "raise SystemExit(4)"], cwd=directory,
                                           log_path=Path(directory) / "other.log", space=lambda: None), 4)

    def test_a_group_found_again_leaves_the_reading_of_space_as_it_was(self):
        """supervise names each process group or session `space` in its loop: a group closed and then found again
        once replaced the reading with a number, and the queue's own gate failed on `'int' object is not callable`."""
        child = Mock(pid=100, returncode=None)
        child.poll.side_effect = [None, None, 4, 4]
        running = {child.pid: (os.getpid(), child.pid, "start")}
        room = Mock(return_value=None)
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(StringIO()), \
                patch.object(processes, "SPACE_POLL", 0), \
                patch.object(processes.subprocess, "Popen", return_value=child), \
                patch.object(processes, "snapshot", side_effect=[running, {}, running, {}]):
            # The second sample misses the live root; the third finds it again. The final census is empty.
            status = processes.supervise(["work"], cwd=directory, space=room)
        self.assertEqual(status, 4)
        self.assertEqual(room.call_count, 2)

    def test_an_admission_whose_record_finds_the_disk_full_stops_its_command(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(StringIO()) as said, \
                patch.object(processes, "SPACE_POLL", 0):
            with resources.Admission("full", timeout=0) as admission:
                self.assertIsNone(admission.short_of_space(directory))
                real = os.open
                def full(path, *arguments, **keywords):
                    if Path(path) == admission.process_record: raise OSError(errno.ENOSPC, "No space left on device")
                    return real(path, *arguments, **keywords)
                with patch.object(resources.os, "open", full), self.assertRaises(processes.OutOfSpace):
                    processes.supervise([sys.executable, "-c", "import time; time.sleep(60)"], cwd=directory, kill_after=5)
            self.assertIn("No space left on device", admission.short_of_space())
            self.assertIn("the process record was not written", said.getvalue())

    def test_supervision_in_an_admission_reads_the_run_floor(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(StringIO()), \
                patch.dict(os.environ, {"QUEUEKEEPER_RUN_FREE_GB": "2"}), patch.object(processes, "SPACE_POLL", 0), \
                patch.object(disk, "volume_usage", return_value=reading(1)):
            with resources.Admission("short", timeout=0), self.assertRaises(processes.OutOfSpace) as raised:
                processes.supervise([sys.executable, "-c", "import time; time.sleep(60)"], cwd=directory, kill_after=5)
            self.assertIn("below QUEUEKEEPER_RUN_FREE_GB=2 GiB", str(raised.exception))


class LaneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def project(self, **lanes):
        (self.root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Space", "lanes": lanes}))

    def run_lane(self, name):
        with patch.object(cli, "source_identity", return_value={}), contextlib.redirect_stderr(StringIO()) as said:
            status = cli.main(["--project", str(self.root), "run", name])
        return status, said.getvalue()

    def receipt(self, name):
        return json.loads((self.root / ".build/queuekeeper" / name / "source.json").read_text())

    def test_a_lane_that_fills_the_disk_waits_for_free_space_before_admission_and_says_so(self):
        os.environ[lane_wait.VARIABLE] = str(self.root / "wait.json")
        self.addCleanup(os.environ.pop, lane_wait.VARIABLE, None)
        with patch.dict(os.environ, {"QUEUEKEEPER_START_FREE_GB": "30"}), \
                patch.object(disk, "volume_usage", return_value=reading(7)), contextlib.ExitStack() as stack, \
                patch("sys.stderr", new_callable=StringIO) as said:
            status = cli.admitted_here(stack, "gate", "Space gate", 0, whole_host=True,
                                       space=(disk.DATA_VOLUME, str(self.root)))
        self.assertEqual(status, resources.BUSY)
        self.assertIn(f"queuekeeper: gate waits: this Mac ({cli.offload_host.mac_name()}) "
                      f"{lane_results.SHORT_OF_SPACE}: ", said.getvalue())
        self.assertIn("below QUEUEKEEPER_START_FREE_GB=30 GiB", said.getvalue())
        self.assertIn("queuekeeper: gate not run on this Mac", said.getvalue())
        record = lane_wait.read(self.root / "wait.json")
        self.assertEqual(record["kind"], lane_wait.SPACE)
        self.assertTrue(lane_wait.words(record).startswith("free disk space: "))
        # Space that comes within the wait admits the lane.
        readings = iter([reading(7), reading(40)])
        with patch.dict(os.environ, {"QUEUEKEEPER_START_FREE_GB": "30"}), patch.object(cli, "SPACE_POLL", 0.01), \
                patch.object(disk, "volume_usage", side_effect=lambda path: next(readings, reading(40))), \
                contextlib.ExitStack() as stack, patch("sys.stderr", new_callable=StringIO) as said:
            admission = cli.admitted_here(stack, "gate", "Space gate", stretched(30), whole_host=True,
                                          space=(str(self.root),))
            self.assertIsInstance(admission, resources.Admission)
        self.assertIn("gate has the disk space it waited for", said.getvalue())

    def test_a_lane_gives_back_its_slots_when_space_falls_below_the_floor_during_admission(self):
        os.environ[lane_wait.VARIABLE] = str(self.root / "wait.json")
        self.addCleanup(os.environ.pop, lane_wait.VARIABLE, None)
        readings = iter([40, 7, 7, 40, 40])
        held = []

        def volume_usage(_path):
            held.append(resources.TOKEN in os.environ)
            return reading(next(readings))

        with patch.dict(os.environ, {"QUEUEKEEPER_START_FREE_GB": "30"}), patch.object(cli, "SPACE_POLL", 0), \
                patch.object(disk, "volume_usage", side_effect=volume_usage), contextlib.ExitStack() as stack, \
                contextlib.redirect_stderr(StringIO()) as said:
            self.assertNotIn(resources.TOKEN, os.environ)
            admission = cli.admitted_here(stack, "gate", "Space gate", stretched(30), whole_host=True,
                                          space=(str(self.root),))
            self.assertIsInstance(admission, resources.Admission, said.getvalue())
        self.assertEqual(held, [False, True, False, False, True])
        self.assertIn("gate gave back its admission, unstarted:", said.getvalue())
        self.assertIn("gate has the disk space it waited for", said.getvalue())

    def test_a_lane_rechecks_its_floor_even_at_the_end_of_its_admission_wait(self):
        marker = self.root / "ran"
        self.project(gate={"command": [sys.executable, "-c", f"open({str(marker)!r}, 'w')"], "wholeHost": True})
        with patch.dict(os.environ, {"QUEUEKEEPER_START_FREE_GB": "30"}), \
                patch.object(disk, "volume_usage", side_effect=[reading(40), reading(7)]), \
                patch.object(cli.remote, "OVERFLOW_TIMEOUT", 0):
            status, said = self.run_lane("gate")
        self.assertEqual(status, resources.BUSY, said)
        self.assertIn("gate gave back its admission, unstarted:", said)
        self.assertIn("below QUEUEKEEPER_START_FREE_GB=30 GiB", said)
        self.assertFalse(marker.exists())

    def test_a_lane_waits_for_its_configured_floor_and_its_wait_names_it(self):
        os.environ[lane_wait.VARIABLE] = str(self.root / "wait.json")
        self.addCleanup(os.environ.pop, lane_wait.VARIABLE, None)
        floor = (12, "lanes.gate.disk.startFreeGB in queuekeeper.json")
        with patch.dict(os.environ), patch.object(disk, "volume_usage", return_value=reading(11)), \
                contextlib.ExitStack() as stack, patch("sys.stderr", new_callable=StringIO) as said:
            os.environ.pop("QUEUEKEEPER_START_FREE_GB", None)
            status = cli.admitted_here(stack, "gate", "Space gate", 0, whole_host=True, space=(str(self.root),),
                                       floor=floor)
        self.assertEqual(status, resources.BUSY)
        self.assertIn("below 12 GiB (lanes.gate.disk.startFreeGB in queuekeeper.json; QUEUEKEEPER_START_FREE_GB "
                      "overrides it)", said.getvalue())
        self.assertIn("lanes.gate.disk.startFreeGB", lane_wait.words(lane_wait.read(self.root / "wait.json")))
        # Negative control: a reading above the default floor is admitted.
        with patch.dict(os.environ), patch.object(disk, "volume_usage", return_value=reading(25)), \
                contextlib.ExitStack() as stack, patch("sys.stderr", new_callable=StringIO):
            os.environ.pop("QUEUEKEEPER_START_FREE_GB", None)
            self.assertIsInstance(cli.admitted_here(stack, "gate", "Space gate", stretched(30), whole_host=True,
                                                    space=(str(self.root),)), resources.Admission)

    def test_a_lane_run_reads_its_floor_from_the_project(self):
        marker = self.root / "ran"
        (self.root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Space",
            "disk": {"startFreeGB": 30}, "lanes": {"gate": {"command": [sys.executable, "-c",
            f"open({str(marker)!r}, 'w')"], "wholeHost": True}}}))
        with patch.dict(os.environ), patch.object(disk, "volume_usage", return_value=reading(20)), \
                patch.object(cli.remote, "OVERFLOW_TIMEOUT", 0):
            os.environ.pop("QUEUEKEEPER_START_FREE_GB", None)
            status, said = self.run_lane("gate")
        self.assertEqual(status, resources.BUSY, said)
        self.assertIn("below 30 GiB (disk.startFreeGB in queuekeeper.json", said)
        self.assertFalse(marker.exists())

    def test_which_lanes_fill_the_disk(self):
        self.assertTrue(cli.fills_disk({"wholeHost": True}, "heavy"))
        self.assertTrue(cli.fills_disk({}, "exclusive"))
        self.assertTrue(cli.fills_disk({"compileFirst": ["make"]}, "heavy"))
        self.assertFalse(cli.fills_disk({}, "heavy"))
        self.assertFalse(cli.fills_disk({}, "light"))

    def test_a_whole_host_lane_run_below_the_start_floor_runs_nothing(self):
        marker = self.root / "ran"
        self.project(gate={"command": [sys.executable, "-c", f"open({str(marker)!r}, 'w')"], "wholeHost": True})
        with patch.dict(os.environ, {"QUEUEKEEPER_START_FREE_GB": "30"}), \
                patch.object(disk, "volume_usage", return_value=reading(7)), \
                patch.object(cli.remote, "OVERFLOW_TIMEOUT", 0):
            status, said = self.run_lane("gate")
        self.assertEqual(status, resources.BUSY, said)
        self.assertIn(lane_results.SHORT_OF_SPACE, said)
        self.assertFalse(marker.exists())

    def test_a_lane_whose_log_cannot_be_written_is_unmeasured_not_failed(self):
        """On 2026-11-15 a spelling lane whose log could not be written was sent back to its session as a failure."""
        self.project(check={"command": [sys.executable, "-c", "print('Ran 1 test')"]})
        with patch.object(cli.processes, "run", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            status, said = self.run_lane("check")
        self.assertEqual(status, lane_results.UNMEASURED, said)
        self.assertIn(f"{lane_results.OUT_OF_SPACE}check on this Mac", said)
        self.assertIn("No space left on device", said)
        recorded = self.receipt("check")
        self.assertEqual(recorded["outcome"], "unmeasured")
        self.assertIn("No space left on device", recorded["outOfSpace"])
        # Negative control: another error a lane's run raises is still the lane's failure.
        with patch.object(cli.processes, "run", side_effect=OSError(errno.EACCES, "Permission denied")):
            status, said = self.run_lane("check")
        self.assertEqual(status, 2, said)
        self.assertNotIn(lane_results.OUT_OF_SPACE, said)

    def test_a_lane_that_fails_with_the_disk_short_is_unmeasured(self):
        self.project(tests={"command": [sys.executable, "-c", "raise SystemExit(1)"]})
        with patch.dict(os.environ, {"QUEUEKEEPER_RUN_FREE_GB": "2"}), \
                patch.object(disk, "volume_usage", return_value=reading(1)):
            status, said = self.run_lane("tests")
        self.assertEqual(status, lane_results.UNMEASURED, said)
        self.assertIn(lane_results.OUT_OF_SPACE, said)
        self.assertEqual(self.receipt("tests")["outcome"], "unmeasured")
        self.assertIn("below QUEUEKEEPER_RUN_FREE_GB=2 GiB", self.receipt("tests")["outOfSpace"])
        # Negative control: with room on the disk, the failure is the lane's.
        status, said = self.run_lane("tests")
        self.assertNotIn(status, (0, lane_results.UNMEASURED), said)
        self.assertEqual(self.receipt("tests")["outcome"], "failed")
        self.assertNotIn(lane_results.OUT_OF_SPACE, said)

    def test_a_lane_the_disk_runs_short_under_ends_promptly_as_unmeasured(self):
        # Fixed: the 60 s sleep outlasts the first reading under any load.
        self.project(slow={"command": [sys.executable, "-c", "import time; time.sleep(60)"]})
        with patch.dict(os.environ, {"QUEUEKEEPER_RUN_FREE_GB": "2"}), patch.object(processes, "SPACE_POLL", 0), \
                patch.object(disk, "volume_usage", return_value=reading(1)):
            began = time.monotonic()
            status, said = self.run_lane("slow")
        self.assertLess(time.monotonic() - began, 45)
        self.assertEqual(status, lane_results.UNMEASURED, said)
        self.assertIn(f"{lane_results.OUT_OF_SPACE}slow on this Mac", said)
        recorded = self.receipt("slow")
        self.assertEqual(recorded["outcome"], "unmeasured")
        self.assertIn("the disk ran short of space", recorded["outOfSpace"])


if __name__ == "__main__":
    unittest.main()
