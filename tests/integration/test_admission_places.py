"""How a checkout or a waiting lane keeps its place on a Mac."""
import contextlib
import fcntl
from io import StringIO
import json
import os
import re
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

import host_isolation
from host_isolation import stretched
from queuekeeper import cli, offload_host, place_holder, remote, resources
from test_support.admission import AdmissionCase


class AdmissionPlaceTests(AdmissionCase):
    def place(self, label="Example gate (waiting, sent by studio)", age=60.0):
        """A waiting whole-host lane's place in this queue as its sender's holder keeps it (place_holder.hold_place),
        owned here by this process: its identity."""
        from queuekeeper import offload_host
        identity = uuid.uuid4().hex
        place_holder.place_held(identity, {"identity": identity, "pid": os.getpid(), "start": resources.process_start(os.getpid()),
                                           "label": label, "queuedAt": time.time() - age, "wholeHost": True,
                                           "heldFor": "studio"})
        return identity

    def queued(self):
        return [waiter["identity"] for waiter in json.loads((resources.slot_directory() / resources.QUEUE).read_text())["waiters"]]

    def test_front_passes_a_waiting_gate_only_when_requested(self):
        os.environ["HEAVY_SLOTS_MAX"] = "2"
        gate = self.place()
        place = resources.Place()
        self.addCleanup(place.leave)
        with self.assertRaises(TimeoutError):
            with resources.Admission("install", place=place, timeout=0): pass
        self.assertEqual(self.queued(), [gate, place.identity])
        self.assertEqual(cli.main(["admissions", "front", place.request]), 0)
        self.assertEqual(self.queued(), [place.identity, gate])
        with resources.Admission("install", place=place, timeout=0):
            self.assertEqual(self.queued(), [gate])
        self.assertEqual(cli.main(["admissions", "front", place.request]), 1)
        with patch.object(cli, "refresh_policy", return_value=None), contextlib.redirect_stderr(StringIO()) as said:
            status = cli.main(["admit", "--front", "--here", "--timeout", "0", "--", sys.executable, "-c", "pass"])
        self.assertEqual(status, 0, said.getvalue())
        self.assertEqual(self.queued(), [gate])

    def test_promoting_an_ordinary_waiter_preserves_running_work_and_other_waiters(self):
        self.hold(0, 1, 2)
        first, second, urgent = resources.Place(), resources.Place(), resources.Place()
        for place in (first, second, urgent):
            self.addCleanup(place.leave)
            with self.assertRaises(TimeoutError):
                with resources.Admission("busy", place=place, timeout=0): pass
        self.assertEqual(resources.front_main([urgent.request]), 0)
        self.assertEqual(self.queued(), [urgent.identity, first.identity, second.identity])
        with self.assertRaisesRegex(TimeoutError, "ordinary work queued ahead"):
            with resources.Admission("later", timeout=0): pass
        with self.assertRaises(TimeoutError):
            with resources.Admission("urgent", place=urgent, timeout=0): pass
        self.assertEqual(self.queued(), [urgent.identity, first.identity, second.identity])

    def test_a_checkout_place_keeps_only_its_pool_and_recovers_when_the_owner_leaves(self):
        with patch.object(Path, "home", return_value=Path(self.temp.name)), patch.object(offload_host, "say"), \
                contextlib.redirect_stderr(StringIO()):
            base = Path.home() / remote.ROOT / "checkouts/example"
            other = base.with_name("other")
            identity = uuid.uuid4().hex
            arrived = time.time() - 60
            place = {"identity": identity, "pid": os.getpid(), "start": resources.process_start(os.getpid()),
                     "label": "gate", "queuedAt": arrived, "wholeHost": True, "heldFor": "studio",
                     "checkoutPool": {"project": "example", "count": 2}}
            place_holder.place_held(identity, place)
            # With two slots free a later request can take one, keeping one for the gate.
            first, one = offload_host.claim(base, 2, "example", wait=False, slot=0)
            self.addCleanup(os.close, one)
            # Arrival order still holds across kinds when an older request needs the last slot.
            _, older = offload_host.claim(base, 2, "example", wait=False, slot=1, arrived=arrived - 1)
            os.close(older)
            # Explicit selection cannot take the last slot, even when the host is idle.
            with self.assertRaisesRegex(offload_host.Refusal, "kept for an earlier whole-host lane"):
                offload_host.claim(base, 2, "example", wait=False, slot=1)
            # No priority over a different project's checkout pool.
            _, unrelated = offload_host.claim(other, 2, "other", wait=False, slot=1)
            os.close(unrelated)
            # The gate claims the reserved checkout under the same coordination lock.
            second, gate = offload_host.claim(base, 2, "example", wait=False, arrived=arrived, held_place=identity)
            try:
                self.assertEqual((first, second), (0, 1))
                # A held gate checkout still keeps capacity even when the pool is full,
                # including between provision and work when the gate holds no heavy slot.
                for stage in ("provision", "work"):
                    with self.assertRaisesRegex(TimeoutError, "every slot is kept for"):
                        with resources.Admission("later", timeout=0): pass
                    with patch.dict(os.environ, {resources.PLACE: identity}):
                        with resources.Admission(stage, timeout=0, whole_host=stage == "work") as admission:
                            self.assertTrue(admission.descriptors)
                self.assertEqual(self.queued(), [identity])
            finally: os.close(gate)
            # An interrupted gate holder has no claim after it leaves; a stale lock record
            # cannot reserve a slot. The next explicit claimant gets exactly the same slot.
            place_holder.place_held(identity)
            _, reused = offload_host.claim(base, 2, "example", wait=False, slot=1)
            os.close(reused)
            self.assertFalse((resources.slot_directory() / resources.QUEUE).exists())

    def test_a_checkout_place_with_a_dirty_slot_and_unknown_holder_does_not_keep_heavy_slots(self):
        with patch.object(Path, "home", return_value=Path(self.temp.name)), contextlib.redirect_stderr(StringIO()):
            base = Path.home() / remote.ROOT / "checkouts/example"
            base.mkdir(parents=True)
            dirty = base / "1/example"
            dirty.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(dirty)], check=True, capture_output=True)
            (dirty / "left-behind").touch()
            lock = os.open(base / "0.lock", os.O_CREAT | os.O_RDWR, 0o644)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # Provision can already have finished while the dispatch still owns its checkout.
                with resources.Admission("provision", timeout=0) as provision:
                    self.assertTrue(provision.descriptors)
                identity = uuid.uuid4().hex
                place_holder.place_held(identity, {"identity": identity, "pid": os.getpid(),
                    "start": resources.process_start(os.getpid()), "label": "gate", "queuedAt": time.time() - 60,
                    "wholeHost": True, "heldFor": "studio", "checkoutPool": {"project": "example", "count": 2}})
                with resources.Admission("checkout owner", timeout=0) as admission:
                    self.assertTrue(admission.descriptors)
                with self.assertRaises(offload_host.Refusal):
                    offload_host.claim(base, 2, "example", wait=False, slot=0)
                with self.assertRaisesRegex(offload_host.Refusal, "has changes a run left"):
                    offload_host.claim(base, 2, "example", wait=False, slot=1)
                self.assertTrue((dirty / "left-behind").exists())
                (dirty / "left-behind").unlink()
                with self.assertRaisesRegex(TimeoutError, "every slot is kept for"):
                    with resources.Admission("later", timeout=0): pass
                place_holder.place_held(identity)
            finally: os.close(lock)

    def test_a_checkout_claim_publishes_its_place_under_the_coordination_lock(self):
        with patch.object(Path, "home", return_value=Path(self.temp.name)):
            base = Path.home() / remote.ROOT / "checkouts/example"
            identity = uuid.uuid4().hex
            write = os.pwrite
            def guarded(descriptor, data, offset):
                with (resources.slot_directory() / "coordination.lock").open("a+") as bridge:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(bridge, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return write(descriptor, data, offset)
            with patch.object(offload_host.os, "pwrite", side_effect=guarded):
                slot, lock = offload_host.claim(base, 1, "example", wait=False, held_place=identity)
            try:
                self.assertEqual(json.loads((base / f"{slot}.lock").read_text())["place"], identity)
            finally: os.close(lock)

    def test_a_malformed_checkout_place_is_not_a_checkout_pool(self):
        valid = {"identity": uuid.uuid4().hex, "heldFor": "studio", "wholeHost": True,
                 "checkoutPool": {"project": "example", "count": 2}}
        self.assertIsNotNone(offload_host.checkout_pool(valid))
        for pool in ({"project": "../outside", "count": 2}, {"project": "example", "count": 5},
                     {"project": "example", "count": True}, {"project": "", "count": 2}):
            with self.subTest(pool=pool):
                self.assertIsNone(offload_host.checkout_pool({**valid, "checkoutPool": pool}))

    def test_a_place_held_for_a_gate_that_waits_on_another_mac_keeps_the_guaranteed_slots_and_its_own_run_passes_it(self):
        """vocaro/queuekeeper#211: a waiting gate takes a place in each Mac's queue. Here it is a queued whole-host
        request, so the guaranteed slots drain toward it; the run its sender then offers names it, and is not held
        back by its own place."""
        os.environ["HEAVY_SLOTS_MAX"] = "2"
        identity = self.place()
        held = "a whole-host lane queued ahead of it: Example gate (waiting, sent by studio)"
        with contextlib.redirect_stderr(StringIO()):
            # Later work takes no guaranteed slot, and a later gate waits its turn.
            with self.assertRaisesRegex(TimeoutError, re.escape(f"every slot is kept for {held}")):
                with resources.Admission("later", timeout=0): pass
            with self.assertRaisesRegex(TimeoutError, re.escape(f"it waits behind {held}")):
                with resources.Admission("another gate", whole_host=True, timeout=0): pass
            # The run sent for the place: its provision lane, one slot, and then the gate, each admitted past it.
            with patch.dict(os.environ, {resources.PLACE: identity}):
                with resources.Admission("provision", timeout=0) as provision:
                    self.assertEqual([slot for slot, _fd in provision.descriptors], [0])
                    # What a command starts does not pass the place its lane was sent for.
                    with resources.child_requests():
                        self.assertNotIn(resources.PLACE, os.environ)
                    self.assertEqual(os.environ[resources.PLACE], identity)
                os.environ.pop(resources.TOKEN, None)
                with resources.Admission("Example gate", whole_host=True, timeout=0) as gate:
                    self.assertEqual([slot for slot, _fd in gate.descriptors], [0, 1])
                    # The place is its holder's to take out, not the run's.
                    self.assertEqual(self.queued(), [identity])
                os.environ.pop(resources.TOKEN, None)
            # Another run's place is not this run's: it holds this one back.
            with patch.dict(os.environ, {resources.PLACE: uuid.uuid4().hex}):
                with self.assertRaisesRegex(TimeoutError, re.escape(f"it waits behind {held}")):
                    with resources.Admission("another gate", whole_host=True, timeout=0): pass
            # Work older than the place still goes first, the run's own included behind it.
            older = uuid.uuid4().hex
            from queuekeeper import offload_host
            place_holder.place_held(older, {"identity": older, "pid": os.getpid(), "start": resources.process_start(os.getpid()),
                                            "label": "an older gate", "queuedAt": time.time() - 600, "wholeHost": True})
            self.assertEqual(self.queued(), [older, identity])
            with patch.dict(os.environ, {resources.PLACE: identity}):
                with self.assertRaisesRegex(TimeoutError, "it waits behind a whole-host lane queued ahead of it: an older gate"):
                    with resources.Admission("Example gate", whole_host=True, timeout=0): pass
            place_holder.place_held(older)
            # A place its sender has not renewed within HEAVY_PLACE_SECONDS holds nothing back.
            with patch.dict(os.environ, {"HEAVY_PLACE_SECONDS": "0"}):
                with resources.Admission("later", timeout=0) as later:
                    self.assertEqual([slot for slot, _fd in later.descriptors], [0])
                os.environ.pop(resources.TOKEN, None)

    def test_a_reading_of_this_mac_does_not_count_the_asking_works_own_place_as_queued_ahead(self):
        from queuekeeper import offload_host, remote
        identity = self.place()
        reading = offload_host.capacity()
        self.assertEqual(reading["kept"], "Example gate (waiting, sent by studio)")
        self.assertIn("which the lane would wait behind", remote.spare({**reading, "screen": None}, "this Mac", whole_host=True))
        for own in (offload_host.capacity(own=identity), offload_host.answer({"capacity": True, "own": identity})):
            self.assertIsNone(own["kept"])
            self.assertIsNone(remote.spare({**own, "screen": None}, "this Mac", whole_host=True))
        # The sender names it in each reading it asks of another Mac while it offers the work.
        with resources.request_order(time.time() - 60, identity), patch.object(remote, "ask", return_value=reading) as ask:
            remote.capacity_there("fake")
        self.assertEqual(ask.call_args.args[1]["own"], identity)
        self.assertIsNone(resources.request_place())
        with patch.object(remote, "ask", return_value=reading) as ask:
            remote.capacity_there("fake")
        self.assertNotIn("own", ask.call_args.args[1])

    def test_gate_identity_follows_a_place_across_slices_and_the_offered_lane_on_another_mac(self):
        place = resources.Place()
        self.hold(0)
        with contextlib.redirect_stderr(StringIO()):
            for _ in range(2):
                with self.assertRaises(TimeoutError), resources.Admission("gate", whole_host=True, timeout=0, place=place):
                    self.fail("admitted")
            waits = self.lines()
            self.assertNotEqual(waits[0]["identity"], waits[1]["identity"])
            self.assertTrue(all(w["gateId"] == place.identity and w["retained"] for w in waits))
            with place.kept(lambda: False, every=0):
                with patch.dict(os.environ, {resources.PLACE: place.identity,
                                              "HEAVY_SLOT_DIR": str(Path(self.temp.name) / "receiver")}):
                    with resources.Admission("gate", whole_host=True, timeout=0, place=resources.Place()):
                        self.assertEqual(self.lines()[-1]["gateId"], place.identity)
            place.leave()
            self.assertEqual(self.lines(), waits)

    def test_a_final_local_gate_timeout_ends_the_wait_without_another_request(self):
        place = resources.Place()
        self.hold(0)
        with contextlib.redirect_stderr(StringIO()), self.assertRaises(TimeoutError), \
                resources.Admission("gate", whole_host=True, timeout=0, place=place):
            self.fail("admitted")
        place.leave()
        entries, unreadable = resources.read_log()
        self.assertEqual(unreadable, 0)
        self.assertEqual([r["event"] for r in entries], ["withdrawn", "gate-expired"])
        self.assertEqual(entries[1]["gateId"], place.identity)
        self.assertIn("1 withdrawn", resources.summarize(entries, wait_breakdown=True)[0])


class HeldPlaceTests(unittest.TestCase):
    """place_holder.hold_place: a waiting whole-host lane's place in this Mac's queue, held by a process of its own for
    the Mac that sent it and renewed by that Mac's words on its standard input (vocaro/queuekeeper#211)."""

    # The holder runs its file by itself, as another Mac is sent it: nothing of the toolkit is on its path.
    HOLD = str(Path(place_holder.__file__))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(root / "slots"), "HEAVY_SLOTS": "2", "HEAVY_SLOTS_MAX": "2",
                                           "HEAVY_POLL_SECONDS": "0.01", "QUEUEKEEPER_GATE_LOCK_FILE": str(root / "gate")})
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop(resources.TOKEN, None)
        self.identity = uuid.uuid4().hex

    def holder(self, identity=..., age=60.0, label="Example gate (waiting, sent by studio)", needs_screen=False,
               source=None, **variables):
        """A holder of the place, and what it first said."""
        request = {"identity": self.identity if identity is ... else identity, "label": label, "age": age, "from": "studio",
                   **({"unlockedScreen": True} if needs_screen else {}), **(source or {})}
        holder = subprocess.Popen([sys.executable, "-I", self.HOLD, json.dumps(request)], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                  preexec_fn=host_isolation.default_signals, env={**os.environ, **variables})
        def end():
            if holder.poll() is None: holder.kill()
            holder.wait()
            for stream in (holder.stdin, holder.stdout, holder.stderr):
                with contextlib.suppress(OSError, ValueError): stream.close()
        self.addCleanup(end)
        return holder, json.loads(holder.stdout.readline() or "null")

    def waiters(self):
        """The live queued requests, as admission reads them."""
        directory = resources.slot_directory()
        with (directory / "coordination.lock").open("a+") as bridge:
            fcntl.flock(bridge, fcntl.LOCK_EX)
            return resources.queued_requests(directory / resources.QUEUE)

    def ended(self, holder):
        holder.wait(timeout=stretched(30))
        return holder.returncode

    def until(self, condition, what):
        deadline = time.monotonic() + stretched(30)
        while not condition():
            self.assertLess(time.monotonic(), deadline, what)
            time.sleep(0.02)

    def test_a_place_says_why_the_lane_takes_the_whole_mac_as_its_sender_does(self):
        self.holder(source={"slotSource": "laneWidth", "askedWidth": 8, "foreground": False})
        with contextlib.redirect_stderr(StringIO()), self.assertRaisesRegex(
                TimeoutError, re.escape("sent by studio) (its configured width of 8 reaches the Mac's slot limit); ")):
            with resources.Admission("later", timeout=0): self.fail("admitted")

    def test_the_holders_file_stands_alone_and_names_the_queue_as_admission_does(self):
        # It is sent to another Mac by itself, so it imports nothing of the toolkit; and it stays out of
        # offload_host.py, which every dispatch carries within what one ssh packet holds.
        import ast
        from queuekeeper import offload_host, remote
        source = Path(place_holder.__file__).read_text()
        imported = {(node.module if isinstance(node, ast.ImportFrom) else alias.name).split(".")[0]
                    for node in ast.walk(ast.parse(source)) if isinstance(node, (ast.Import, ast.ImportFrom))
                    for alias in node.names}
        self.assertLessEqual(imported, set(sys.stdlib_module_names))
        self.assertNotIn("hold_place", Path(offload_host.__file__).read_text())
        self.assertLess(len(remote.login(remote.host_command(source, json.dumps({"label": "x" * 400}))).encode()), 16 * 1024)
        self.assertEqual((place_holder.QUEUE, place_holder.PLACE_SECONDS, place_holder.SLOTS),
                         (resources.QUEUE, resources.PLACE_SECONDS, offload_host.SLOTS))
        self.assertEqual(place_holder.slot_directory(), resources.slot_directory())
        self.assertEqual(place_holder.slot_directory(), offload_host.slot_directory())
        with patch.dict(os.environ):
            os.environ.pop("HEAVY_SLOT_DIR")
            self.assertEqual(place_holder.slot_directory(), offload_host.slot_directory())
        self.assertEqual(offload_host.PLACE_VARIABLE, resources.PLACE)

    def test_it_takes_the_place_at_the_lanes_arrival_as_a_request_admission_knows(self):
        from queuekeeper import offload_host
        mine = {"pid": os.getpid(), "start": resources.process_start(os.getpid())}
        for name, age in (("older", 600), ("newer", 5)):
            place_holder.place_held(name * 8, {**mine, "identity": name * 8, "label": name, "queuedAt": time.time() - age,
                                               "ordinary": True})
        before = time.time()
        holder, said = self.holder(age=60.0)
        self.assertEqual((said["place"], said["pid"]), ("held", holder.pid))
        waiters = self.waiters()
        self.assertEqual([waiter["label"] for waiter in waiters], ["older", "Example gate (waiting, sent by studio)", "newer"])
        place = waiters[1]
        self.assertEqual((place["identity"], place["pid"], place["wholeHost"], place["heldFor"]),
                         (self.identity, holder.pid, True, "studio"))
        self.assertNotIn("ordinary", place)
        # Its arrival is the lane's, by this Mac's clock; and admission of any toolkit finds its owner running.
        self.assertAlmostEqual(place["queuedAt"], before - 60.0, delta=stretched(15))
        self.assertTrue(resources.running(place))
        self.assertLessEqual(time.time() - place["seen"], stretched(15))
        # Admission keeps the guaranteed slots for it, and a reading says so, except to the work it is held for.
        with contextlib.redirect_stderr(StringIO()):
            with self.assertRaisesRegex(TimeoutError, "kept for a whole-host lane queued ahead of it: Example gate"):
                with resources.Admission("later", timeout=0): pass
        self.assertEqual(offload_host.capacity()["kept"], "Example gate (waiting, sent by studio)")
        self.assertIsNone(offload_host.capacity(own=self.identity)["kept"])
        # It holds no slot, no checkout and no admission.
        self.assertEqual(offload_host.capacity()["busy"], [])
        self.assertFalse(resources.guard_path(os.environ).exists())

    def test_the_senders_word_renews_it_and_puts_back_a_place_that_was_dropped(self):
        from queuekeeper import offload_host
        holder, _said = self.holder()
        first = self.waiters()[0]["seen"]
        time.sleep(0.05)
        holder.stdin.write("still\n")
        holder.stdin.flush()
        self.until(lambda: self.waiters() and self.waiters()[0]["seen"] > first, "the place was not renewed")
        arrived = self.waiters()[0]["queuedAt"]
        # Dropped, as by a queue admission could not read and began again: the next word puts it back as it arrived.
        place_holder.place_held(self.identity)
        self.assertEqual(self.waiters(), [])
        holder.stdin.write("still\n")
        holder.stdin.flush()
        self.until(lambda: self.waiters(), "the place was not put back")
        self.assertEqual((self.waiters()[0]["identity"], self.waiters()[0]["queuedAt"]), (self.identity, arrived))
        self.assertIsNone(holder.poll())

    def test_the_senders_leave_its_end_and_a_stop_each_take_the_place_out_at_once(self):
        def leave(holder):
            holder.stdin.write("leave\n")
            holder.stdin.flush()
        for name, how in (("leave", leave), ("the connection's end", lambda holder: holder.stdin.close()),
                          ("SIGTERM", lambda holder: holder.terminate()),
                          ("SIGHUP", lambda holder: holder.send_signal(signal.SIGHUP))):
            with self.subTest(name):
                holder, _said = self.holder()
                self.assertEqual(len(self.waiters()), 1)
                how(holder)
                self.assertEqual(self.ended(holder), 0, holder.stderr.read())
                self.assertFalse((resources.slot_directory() / resources.QUEUE).exists())

    def test_a_holder_that_is_killed_leaves_a_place_admission_drops(self):
        holder, _said = self.holder()
        holder.kill()
        holder.wait()
        # Its record is still written, and holds nothing: admission drops a request whose process has ended.
        self.assertEqual(json.loads((resources.slot_directory() / resources.QUEUE).read_text())["waiters"][0]["identity"],
                         self.identity)
        self.assertEqual(self.waiters(), [])
        with contextlib.redirect_stderr(StringIO()), resources.Admission("later", timeout=0) as later:
            self.assertEqual([slot for slot, _fd in later.descriptors], [0])

    def test_a_silent_sender_lets_the_place_lapse_and_then_the_holder_takes_it_out(self):
        from queuekeeper import offload_host
        # The connection stays open and says nothing, as a sender asleep leaves it.
        holder, _said = self.holder(HEAVY_PLACE_SECONDS="1")
        self.assertEqual(offload_host.capacity()["kept"], "Example gate (waiting, sent by studio)")
        with patch.dict(os.environ, {"HEAVY_PLACE_SECONDS": "1"}):
            # Within HEAVY_PLACE_SECONDS of its last word it holds nothing back, though its holder still runs.
            self.until(lambda: offload_host.capacity()["kept"] is None, "the place went on holding work back")
            with contextlib.redirect_stderr(StringIO()), resources.Admission("later", timeout=0) as later:
                self.assertEqual([slot for slot, _fd in later.descriptors], [0])
        self.assertEqual(self.ended(holder), 0, holder.stderr.read())
        self.assertFalse((resources.slot_directory() / resources.QUEUE).exists())

    def test_a_second_holder_of_the_same_place_replaces_the_first_ones_record(self):
        first, _said = self.holder()
        second, said = self.holder()
        self.assertEqual(said["place"], "held")
        self.assertEqual([waiter["pid"] for waiter in self.waiters()], [second.pid])
        # The first one's end takes out the record of that identity, and the second's next word puts it back.
        first.stdin.close()
        self.ended(first)
        second.stdin.write("still\n")
        second.stdin.flush()
        self.until(lambda: [waiter["pid"] for waiter in self.waiters()] == [second.pid], "the place was not put back")

    # Recorded `ioreg -n Root -d1 -a` of each Mac's screens (tests/mac_desktop).
    SCREENS = Path(__file__).resolve().parents[1] / "mac_desktop/fixtures/ScreenState"

    def show(self, recording, name):
        """Have recording, the file a holder reads its Mac's screen from, be the recorded screen name, whole at once."""
        staged = recording.with_name("staged.plist")
        shutil.copy(self.SCREENS / name, staged)
        os.replace(staged, recording)

    def test_the_holder_reads_a_screen_as_placement_reads_it(self):
        # The holder imports nothing of the toolkit, so it reads the screen itself: the two readings must agree, or a
        # place would be kept on a Mac that placement never sends the lane to (vocaro/queuekeeper#214).
        import plistlib
        from queuekeeper import offload_host
        self.assertEqual(place_holder.SCREEN_RECORDING, offload_host.SCREEN_RECORDING)
        recordings = sorted(self.SCREENS.glob("*.plist"))
        self.assertGreaterEqual(len(recordings), 8)
        damaged = [b"", b"not a property list", plistlib.dumps([]), plistlib.dumps({"IOConsoleUsers": 3}),
                   plistlib.dumps({"IOConsoleUsers": [{"kCGSSessionOnConsoleKey": True, "CGSSessionScreenIsLocked": "yes"}]}),
                   plistlib.dumps({"IOConsoleLocked": True, "IOConsoleUsers": [{"kCGSSessionOnConsoleKey": True}]})]
        states = set()
        for name, found in [*((recording.name, recording.read_bytes()) for recording in recordings),
                            *((f"damaged {index}", found) for index, found in enumerate(damaged))]:
            state, why = place_holder.screen(found)
            self.assertEqual(state, offload_host.screen(found)["state"], name)
            self.assertEqual(why is None, state == "unlocked", name)
            states.add(state)
        self.assertEqual(states, {"unlocked", "locked", "unknown"})
        self.assertEqual(place_holder.screen((self.SCREENS / "second-mac-locked-by-hand.plist").read_bytes()),
                         ("locked", "CGSSessionScreenIsLocked and IOConsoleLocked"))
        self.assertEqual(place_holder.screen((self.SCREENS / "second-mac-no-console-session.plist").read_bytes()),
                         ("unknown", "no login session is on the console"))
        # A recording that cannot be read is unknown to both, never unlocked.
        with patch.dict(os.environ, {place_holder.SCREEN_RECORDING: str(Path(self.temp.name) / "missing.plist")}):
            self.assertEqual((place_holder.screen()[0], offload_host.screen()["state"]), ("unknown", "unknown"))

    def test_a_lane_that_needs_an_unlocked_screen_has_its_place_only_while_the_screen_reads_unlocked(self):
        """vocaro/queuekeeper#214: a place on a Mac whose screen is locked would keep its guaranteed slots for a lane
        that Mac cannot run, so such a lane took no place anywhere. Its holder now keeps the place only while its
        Mac's screen reads unlocked."""
        from queuekeeper import offload_host
        recording = Path(self.temp.name) / "screen.plist"
        # A lapse no step here outlasts, so that the holder looks at the screen every PLACE_POLL seconds.
        reads = {place_holder.SCREEN_RECORDING: str(recording), "HEAVY_PLACE_SECONDS": "600"}

        def word(holder):
            holder.stdin.write("still\n")
            holder.stdin.flush()

        said = lambda holder: json.loads(holder.stdout.readline() or "null")
        self.show(recording, "second-mac-locked-idle.plist")
        holder, first = self.holder(needs_screen=True, **reads)
        # Locked as it starts: it says so, holds no place, and keeps nothing from later work.
        self.assertEqual(first, {"place": "none", "pid": holder.pid, "screen": "locked", "why": "CGSSessionScreenIsLocked"})
        self.assertEqual(self.waiters(), [])
        self.assertIsNone(offload_host.capacity()["kept"])
        with contextlib.redirect_stderr(StringIO()), resources.Admission("later", timeout=0) as later:
            self.assertEqual([slot for slot, _fd in later.descriptors], [0])
        # Each word below is followed by the line it brings, so that the holder has read every word sent before
        # the screen changes again: on a busy Mac it may read a word well after the test wrote it. A screen that
        # cannot be told to be unlocked holds no place either, as placement never guesses one unlocked.
        self.show(recording, "second-mac-no-console-session.plist")
        word(holder)
        self.assertEqual(said(holder), {"place": "none", "pid": holder.pid, "screen": "unknown",
                                        "why": "no login session is on the console"})
        self.assertEqual(self.waiters(), [])
        # Unlocked, the place comes with the sender's next word and not before it, at the lane's arrival.
        self.show(recording, "second-mac-unlocked.plist")
        time.sleep(0.3)
        self.assertEqual(self.waiters(), [])
        before = time.time()
        word(holder)
        held = said(holder)
        self.assertEqual((held["place"], held["pid"]), ("held", holder.pid))
        self.until(self.waiters, "the place was not taken once the screen read unlocked")
        [place] = self.waiters()
        self.assertEqual((place["identity"], place["wholeHost"], place["queuedAt"]), (self.identity, True, held["queuedAt"]))
        self.assertAlmostEqual(place["queuedAt"], before - 60.0, delta=stretched(15))
        self.assertEqual(offload_host.capacity()["kept"], "Example gate (waiting, sent by studio)")
        # Locked again, the place goes within the holder's own look at the screen, before any word from the sender.
        self.show(recording, "second-mac-locked-by-hand.plist")
        self.assertEqual(said(holder), {"place": "none", "pid": holder.pid, "screen": "locked",
                                        "why": "CGSSessionScreenIsLocked and IOConsoleLocked"})
        self.until(lambda: not self.waiters(), "the place outlived the lock")
        self.assertFalse((resources.slot_directory() / resources.QUEUE).exists())
        # Unlocked again, the next word puts it back.
        self.show(recording, "second-mac-unlocked.plist")
        word(holder)
        held_again = said(holder)
        self.assertEqual((held_again["place"], held_again["queuedAt"]), ("held", held["queuedAt"]))
        self.until(self.waiters, "the place was not taken again")
        [restored] = self.waiters()
        self.assertEqual((restored["identity"], restored["queuedAt"]), (self.identity, place["queuedAt"]))
        # It ends as any holder does, and leaves nothing.
        holder.stdin.close()
        self.assertEqual(self.ended(holder), 0, holder.stderr.read())
        self.assertFalse((resources.slot_directory() / resources.QUEUE).exists())

    def test_a_lane_that_needs_no_unlocked_screen_keeps_its_place_on_a_locked_mac(self):
        recording = Path(self.temp.name) / "screen.plist"
        self.show(recording, "second-mac-locked-by-hand.plist")
        holder, said = self.holder(**{place_holder.SCREEN_RECORDING: str(recording)})
        self.assertEqual(said["place"], "held")
        self.assertEqual([waiter["identity"] for waiter in self.waiters()], [self.identity])

    def test_a_request_with_no_identity_of_a_place_is_refused(self):
        for identity in ("", "not-hex", "A" * 32, None, 7):
            with self.subTest(identity=identity):
                holder, said = self.holder(identity=identity)
                self.assertIn("a place needs an identity of 32 hex digits", said["error"])
                self.assertEqual(self.ended(holder), 2)
                self.assertFalse((resources.slot_directory() / resources.QUEUE).exists())
