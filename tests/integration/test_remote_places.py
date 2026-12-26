"""RemoteQueuePlaceTests, one of the integration.test_remote modules (vocaro/queuekeeper#631). The places that
waiting work takes in another Mac's queue, and exclusive work's offers to it."""
import contextlib
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import offload_host, remote, resources
from queuekeeper import waiting
import host_isolation
from test_support import apple_host
from host_isolation import stretched
from test_support.remote_farm import RemoteCase, SCREENS, commit_all, without_toolkit

# Shard these individually, as the fake-farm dispatch tests of test_remote are: together their real Queuekeeper runs
# can bound the suite.
shard_by = "test"


class RemoteQueuePlaceTests(RemoteCase):
    """The places that waiting work takes in another Mac's queue, and exclusive work's offers to it."""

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

    def places_there(self):
        """The requests queued in another Mac's admission queue, as its queue file records them."""
        try: return json.loads((Path(os.environ["FAKE_SLOTS"]) / resources.QUEUE).read_text())["waiters"]
        except FileNotFoundError: return []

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

    @without_toolkit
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

    @without_toolkit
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

    @without_toolkit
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

    def test_a_lane_whole_host_by_its_width_takes_a_place_on_the_farm_mac_and_runs_there_once_its_slots_drain(self):
        """A lane that declares a width reaching every slot of a Mac is a whole-host lane there, and a "wholeHost" lane's
        place is its place too (vocaro/queuekeeper#690). Until then it held none, and work that arrived after a gate
        that waited was admitted on the other Mac ahead of it."""
        self.quick_places()
        settings = json.loads((self.project / "queuekeeper.json").read_text())
        del settings["lanes"]["suites"]["wholeHost"]
        # Wider than any Mac's slots, whatever the limits of the Mac that runs this test.
        settings["lanes"]["suites"]["width"] = 64
        (self.project / "queuekeeper.json").write_text(json.dumps(settings, indent=2))
        seen = {}
        with contextlib.ExitStack() as here, contextlib.ExitStack() as there:
            here.enter_context(self.busy_here())
            there.enter_context(self.busy_mac(kind=None))
            def release():
                seen["places"] = self.places_there()
                there.close()
            status, output = self.waits_there("suites", "holds a place in fake's queue while it waits", release)
        self.assertEqual(status, 0, output)
        [place] = seen["places"]
        self.assertEqual((place["wholeHost"], place["heldFor"]), (True, offload_host.mac_name()))
        # The run sent there was admitted past its own place, and left none behind.
        self.assertNotIn("kept for a whole-host lane queued ahead", output.split("holds a place in fake's queue")[1])
        receipt = json.loads((self.project / ".build/queuekeeper/remote/suites/source.json").read_text())
        self.assertEqual(receipt["ranOn"], "fake")
        self.assertEqual(self.places_there(), [])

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


if __name__ == "__main__":
    unittest.main()
