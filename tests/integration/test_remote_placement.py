"""RemotePlacementTests, one of the integration.test_remote modules (vocaro/queuekeeper#631). Which Mac of the farm
takes work: arrival, load, screen, settings and labels."""
import contextlib
import fcntl
import gc
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import cli, lane_results, offload_host, remote, resources
from queuekeeper import waiting
import host_isolation
from test_support import apple_host
from host_isolation import stretched
from test_support import farm as farm_fixture
from test_support.remote_farm import RemoteCase, SCREENS, commit_all, durable_scratch, ignored_exceptions

# Shard these individually, as the fake-farm dispatch tests of test_remote are: together their real Queuekeeper runs
# can bound the suite.
shard_by = "test"


class RemotePlacementTests(RemoteCase):
    """Which Mac of the farm takes work: arrival, load, screen, settings and labels."""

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


if __name__ == "__main__":
    unittest.main()
