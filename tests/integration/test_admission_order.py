"""How exclusive, whole-host, model and ordinary requests take turns."""
import contextlib
from datetime import datetime, timedelta, timezone
import fcntl
from io import StringIO
import json
import os
import re
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from unittest.mock import patch
import uuid

import host_isolation  # noqa: F401 -- protect host services before test imports
from host_isolation import stretched
from queuekeeper import cli, lane_timing, processes, resources
from test_support.admission import AdmissionCase, mine


class QueuedRequests(AdmissionCase):
    def request_exclusive(self, label, **variables):
        """An exclusive request in a process of its own, and the line it printed when it began to wait."""
        request, line = self.request(label, exclusive=True, variables=variables)
        # Any whole seconds: at a load near 500 a first attempt took over a second (#128).
        self.assertRegex(line, r"heavy: waiting \(\d+s\): ")
        return request, line

    def admitted(self, count):
        """The labels of the requests admitted so far, once there are count of them."""
        log, deadline = Path(self.temp.name) / "admitted.log", time.monotonic() + stretched(30)
        while True:
            labels = log.read_text().split() if log.exists() else []
            if len(labels) >= count: return labels
            self.assertLess(time.monotonic(), deadline, f"{count} requests were not admitted")
            time.sleep(0.01)

    def waiter(self, label, **fields):
        """A queued request's record, as admission writes it, for this process, which runs as itself."""
        return {"identity": uuid.uuid4().hex, "pid": os.getpid(), "start": resources.process_start(os.getpid()),
                "label": label, **fields}

    def queue(self, *waiters):
        queue = resources.slot_directory() / resources.QUEUE
        queue.parent.mkdir(parents=True, exist_ok=True)
        queue.write_text(json.dumps({"vocaroEngineering": 1, "waiters": list(waiters)}))
        return queue

    def withdrawn(self):
        """The kind of the last refusal of each withdrawn request the log records."""
        lines = [json.loads(line) for line in resources.log_path().read_text().splitlines()]
        return [line["wait"]["last"] for line in lines if line["event"] == "withdrawn"]


class ExclusiveTests(QueuedRequests):
    def test_exclusive_admission_holds_all_legacy_slots_and_nested_calls_reuse_it(self):
        with resources.Admission("test", exclusive=True, timeout=0):
            self.assertIsNone(resources.take_slot(resources.slot_directory(), 3))
            with resources.Admission("nested", timeout=0) as nested:
                self.assertTrue(nested.reused)
            self.assertTrue(Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard").exists())
        self.assertFalse(Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard").exists())

    def test_exclusive_escalation_inside_shared_work_fails_instead_of_deadlocking(self):
        with resources.Admission("shared", timeout=0):
            with self.assertRaises(RuntimeError):
                with resources.Admission("exclusive", exclusive=True, timeout=0): pass

    def running_work(self, *owners):
        """Guard entries for this process, which runs as itself: (label, seconds since admission, timing lane)."""
        now, start = datetime.now(timezone.utc), resources.process_start(os.getpid())
        guard = resources.guard_path(os.environ)
        guard.parent.mkdir(parents=True, exist_ok=True)
        admitted = [now - timedelta(seconds=ago) if ago is not None else None for _label, ago, _lane in owners]
        resources.publish_guard(guard, {"vocaroEngineering": 1, "owners": {f"holder{index}": {
            "pid": os.getpid(), "start": start, "label": label, "exclusive": False, "model": False,
            **({"admitted": at.isoformat(timespec="seconds")} if at else {}),
            **({"timingLane": {"project": "ExampleProject", "lane": lane}} if lane else {})}
            for index, ((label, _ago, lane), at) in enumerate(zip(owners, admitted))}})
        return admitted

    def refused_behind(self, label):
        """What a one-slot request behind the queued exclusive request label is told as it stops waiting."""
        queue = self.queue(self.waiter(label))
        before = queue.read_text()
        with contextlib.redirect_stderr(StringIO()) as error, self.assertRaises(TimeoutError) as raised:
            with resources.Admission("asked", timeout=0): self.fail("admitted ahead of exclusive work")
        # Only the words name the running work: the request ahead keeps its place, and the refusal keeps its kind.
        self.assertEqual(json.loads(queue.read_text()), json.loads(before))
        wait = self.lines()[-1]["wait"]
        self.assertEqual((wait["refusals"], wait["blockers"]), ({"exclusive": 1}, {"exclusiveAhead": 1}))
        said, = re.findall(r"heavy: waiting \(\d+s\): (.*)\n", error.getvalue())
        self.assertIn(f": {said}; waited ", str(raised.exception))
        return said

    def clock(self, moment):
        moment, today = moment.astimezone(), datetime.now().astimezone().date()
        return moment.strftime("%H:%M" if moment.date() == today else "%Y-%m-%d %H:%M")

    def test_a_request_behind_queued_exclusive_work_is_told_which_running_work_that_work_waits_for(self):
        """vocaro/queuekeeper#579: the refusal named the queued exclusive request alone, not the work holding the Mac."""
        for at in range(30, 35): lane_timing.record("ExampleProject", "build", 1000, at=at)
        ahead = "it waits behind exclusive work queued ahead of it: bench"
        cases = [("its usual end", 60, "build", "usually done by {end}"),
                 ("no timing lane", 60, None, "end unknown: no lane history"),
                 ("too few runs", 60, "seldom", "end unknown: too few passing runs of its lane here"),
                 ("past its usual time", 1200, "build", "end unknown: past its usual time"),
                 ("admitted on another day", 2 * 86400, None, "end unknown: no lane history")]
        for name, ago, lane, end in cases:
            with self.subTest(name):
                admitted, = self.running_work(("ExampleProject work", ago, lane))
                end = end.format(end=self.clock(admitted + timedelta(seconds=1000)))
                self.assertEqual(self.refused_behind("bench"), f"{ahead}, which needs every slot and waits for: "
                                 f"ExampleProject work (since {self.clock(admitted)}, {end})")
        with self.subTest("no readable admission time"):
            self.running_work(("ExampleProject work", None, "build"))
            self.assertEqual(self.refused_behind("bench"), f"{ahead}, which needs every slot and waits for: "
                             "ExampleProject work (since an unknown time, end unknown)")
        with self.subTest("no running admission recorded"):
            self.running_work()
            self.assertEqual(self.refused_behind("bench"), ahead)

    def test_the_running_work_named_behind_queued_exclusive_work_is_bounded_and_the_longest_running_first(self):
        found = self.running_work(("second", 300, None), ("fifth", 60, None), ("first", 400, None), ("no time", None, None),
                                  ("x" * 500, 200, None))
        said = self.refused_behind("bench")
        named = [f"{label} (since {self.clock(at)}, end unknown: no lane history)"
                 for label, at in [("first", found[2]), ("second", found[0]), ("x" * resources.LABEL_LIMIT, found[4])]]
        self.assertEqual(said.partition(" and waits for: ")[2], "; ".join([*named, "and 2 more"]))

    def test_the_running_work_named_behind_queued_exclusive_work_reads_each_lane_s_history_once_a_minute(self):
        self.running_work(("one", 60, "build"), ("two", 60, "build"))
        self.queue(self.waiter("bench"))
        request = resources.Admission("asked", timeout=0)
        with patch.object(lane_timing, "holder_baseline", return_value={"p90": 600}) as read:
            for _ in range(5): self.assertFalse(request._attempt())
        self.assertEqual(read.call_count, 1)

    def start(self, label, ago=0, **kind):
        """An admission in this process, admitted now, whose guard entry then says that it was admitted ago seconds back."""
        with contextlib.redirect_stderr(StringIO()):
            running = resources.Admission(label, timeout=0, **kind).__enter__()
        # What this process asks next is a request of its own, not work nested in this one.
        os.environ.pop(resources.TOKEN)
        if ago: self.backdate(running, ago)
        return running

    def backdate(self, running, ago):
        state = json.loads(running.guard.read_text())
        moment = datetime.now(timezone.utc) - timedelta(seconds=ago)
        state["owners"][running.identity]["admitted"] = moment.isoformat(timespec="seconds")
        resources.publish_guard(running.guard, state)

    def end(self, running):
        running.__exit__(None, None, None)
        os.environ.pop(resources.TOKEN, None)

    def exclusive_asked(self, label, ago):
        """An exclusive request that first asked ago seconds back, refused once and so queued."""
        with resources.request_order(time.time() - ago): request = resources.Admission(label, exclusive=True, timeout=0)
        self.assertFalse(request._attempt())
        return request

    def queued_labels(self):
        queue = resources.slot_directory() / resources.QUEUE
        return [waiter["label"] for waiter in json.loads(queue.read_text())["waiters"]] if queue.exists() else []

    def strictly_refused(self, label="later", behind="bench", kind="exclusive", blocker="exclusiveAhead", **asked):
        """A request that may not pass stops waiting for the queued request, exactly as under strict order."""
        with contextlib.redirect_stderr(StringIO()), self.assertRaisesRegex(TimeoutError, f"queued ahead of it: {behind}"):
            with resources.Admission(label, timeout=0, **asked): self.fail("passed")
        line = self.lines()[-1]
        self.assertNotIn("passedExclusive", line)
        self.assertEqual((line["wait"]["refusals"], line["wait"]["blockers"]), ({kind: 1}, {blocker: 1}))

    def test_one_slot_work_passes_queued_exclusive_work_while_a_holder_from_before_it_has_run_ten_minutes(self):
        """vocaro/queuekeeper#579: an exclusive request waited over an hour for one untimed holder, whose end nobody
        could estimate, and every later one-slot request waited with it beside three to six idle slots."""
        holder = self.start("dsa-book", ago=4200)
        bench = self.exclusive_asked("StaticSVG bench", ago=3600)
        record = json.loads((resources.slot_directory() / resources.QUEUE).read_text())["waiters"]
        with contextlib.redirect_stderr(StringIO()) as error:
            later = resources.Admission("later", timeout=0).__enter__()
        os.environ.pop(resources.TOKEN)
        # It is told what any admitted request is, as a backfilled one is.
        self.assertRegex(error.getvalue(), r"\Aheavy: slot 1 after \d+s: later\n\Z")
        self.assertEqual(json.loads((resources.slot_directory() / resources.QUEUE).read_text())["waiters"], record)
        admitted = [line for line in self.lines() if line["event"] == "admitted"]
        self.assertNotIn("passedExclusive", admitted[0])
        asked = datetime.fromtimestamp(bench.ordered, timezone.utc).isoformat(timespec="milliseconds")
        since = json.loads(holder.guard.read_text())["owners"][holder.identity]["admitted"]
        self.assertEqual(admitted[1]["passedExclusive"], [
            {"request": bench.request, "pid": os.getpid(), "label": "StaticSVG bench", "askedAt": asked,
             "holder": {"identity": holder.identity, "label": "dsa-book", "admitted": since}}])
        # The exclusive request still needs every slot, and starts once both have ended.
        self.assertFalse(bench._attempt())
        self.end(holder)
        self.assertFalse(bench._attempt())
        self.end(later)
        self.assertTrue(bench._attempt())
        self.assertEqual([slot for slot, _fd in bench.descriptors], [0, 1, 2])
        self.end(bench)

    def test_one_slot_work_does_not_pass_queued_exclusive_work_without_such_a_holder(self):
        now = time.time()
        # A holder admitted within the second in which the exclusive request asked may have been admitted after it:
        # the guard records whole seconds.
        cases = [("it has run under ten minutes", [590], now - 300), ("it was admitted after the request asked", [4000], now - 4200),
                 ("one under ten minutes, one admitted after", [590, 4000], now - 4200),
                 ("admitted in the second of the ask", [4000], int(now) - 4000 + 0.999), ("no holder runs", [], now - 3600),
                 ("its admission time is missing", [None], now - 3600), ("no time of the ask", [4000], None),
                 ("no usable time of the ask", [4000], float("nan"))]
        for name, holders, asked in cases:
            with self.subTest(name):
                self.running_work(*((f"holder {ago}", ago, None) for ago in holders))
                bench = self.waiter("bench", **({"queuedAt": asked} if asked is not None else {}))
                self.queue(bench)
                self.strictly_refused()
                self.assertEqual(self.queued_labels(), ["bench"])
        for name, admitted in [("without a time zone", "2020-01-01T00:00:00"), ("in the future", "2999-01-01T00:00:00+00:00"),
                               ("no time at all", "yesterday")]:
            with self.subTest(f"an admission time {name}"):
                self.running_work(("holder", 4000, None))
                guard = resources.guard_path(os.environ)
                state = json.loads(guard.read_text())
                state["owners"]["holder0"]["admitted"] = admitted
                resources.publish_guard(guard, state)
                self.queue(self.waiter("bench", queuedAt=now - 3600))
                self.strictly_refused()

    def test_the_longest_running_holder_from_before_the_exclusive_request_is_the_one_recorded(self):
        # One whose admission time cannot be read never lets work pass, and stops no other holder from doing so.
        self.running_work(("newer", 700, None), ("oldest", 5000, None), ("unread", None, None), ("after it", 300, None))
        self.queue(self.waiter("bench", queuedAt=time.time() - 650))
        self.end(self.start("later"))
        passed, = [line for line in self.lines() if line["event"] == "admitted"][-1]["passedExclusive"]
        self.assertEqual((passed["label"], passed["holder"]["label"]), ("bench", "oldest"))

    def test_nothing_new_passes_once_the_last_holder_from_before_the_exclusive_request_has_ended(self):
        holder = self.start("holder", ago=4200)
        bench = self.exclusive_asked("bench", ago=3600)
        passed = self.start("passed")
        self.end(holder)
        self.strictly_refused()
        # What passed overruns: it has now held its slot for longer than ten minutes, and still lets nothing pass.
        self.backdate(passed, 3000)
        self.strictly_refused()
        self.assertFalse(bench._attempt())
        self.end(passed)
        self.strictly_refused()
        self.assertTrue(bench._attempt())
        self.assertEqual([slot for slot, _fd in bench.descriptors], [0, 1, 2])
        os.environ.pop(resources.TOKEN)
        # Exclusive work runs alone, however long it runs.
        self.backdate(bench, 4000)
        with contextlib.redirect_stderr(StringIO()), \
                self.assertRaisesRegex(TimeoutError, "it waits behind exclusive work holding the host: bench"):
            with resources.Admission("beside", timeout=0): self.fail("admitted beside exclusive work")
        self.end(bench)
        self.end(self.start("afterward"))
        self.assertNotIn("passedExclusive", self.lines()[-2])

    def test_either_side_of_a_pass_may_be_withdrawn(self):
        holder = self.start("holder", ago=4200)
        with self.subTest("the exclusive request"):
            bench = self.exclusive_asked("bench", ago=3600)
            passed = self.start("passed")
            with self.assertRaises(TimeoutError): raise bench._withdraw(TimeoutError("withdrawn"))
            self.assertEqual(self.queued_labels(), [])
            self.end(passed)
            self.end(self.start("later"))
            self.assertEqual(["passedExclusive" in line for line in self.lines()
                              if line["event"] == "admitted" and line["label"] != "holder"], [True, False])
        with self.subTest("the request that would pass, while a limit keeps it waiting"):
            bench = self.exclusive_asked("second bench", ago=3600)
            waiting = resources.Admission("waiting", timeout=0)
            with patch.object(resources, "cpu_busy", return_value=(99.0, 15.0)): self.assertFalse(waiting._attempt())
            self.assertEqual(self.queued_labels(), ["second bench", "waiting"])
            with self.assertRaises(TimeoutError): raise waiting._withdraw(TimeoutError("withdrawn"))
            self.assertNotIn("passedExclusive", self.lines()[-1])
            self.assertEqual(self.queued_labels(), ["second bench"])
        with self.subTest("work that passed, stopped as it runs"):
            passed = self.start("stopped")
            passed.__exit__(processes.Interrupted, processes.Interrupted(signal.SIGTERM, "in a test"), None)
            os.environ.pop(resources.TOKEN, None)
            self.end(holder)
            self.assertTrue(bench._attempt())
            self.end(bench)

    def test_one_slot_work_passes_only_when_exclusive_requests_it_may_pass_are_all_that_holds_it_back(self):
        """vocaro/queuekeeper#579: work that passes exclusive work still waits behind a whole-host lane queued ahead."""
        now = time.time()
        os.environ["HEAVY_SETTLE_SECONDS"] = "0"
        self.running_work(("holder", 4200, None), ("newer", 700, None))
        first, second = self.waiter("bench", queuedAt=now - 3600), self.waiter("second", queuedAt=now - 650)
        gate = self.waiter("gate", wholeHost=True, queuedAt=now - 60, seen=now + 60)
        place = {**self.waiter("gate", wholeHost=True, queuedAt=now - 60, seen=now + 60), "heldFor": "studio"}
        wide = self.waiter("gate", wholeHost=True, width=2, queuedAt=now - 60, seen=now + 60)
        for name, lane in [("whole-host lane", gate), ("place for another Mac's lane", place), ("wide lane", wide)]:
            with self.subTest(name):
                self.queue(first, lane)
                self.strictly_refused()
        with self.subTest("the whole-host lane first"):
            self.queue(gate, {**first, "queuedAt": now - 30})
            self.strictly_refused(behind="gate", kind="wholeHost", blocker="wholeHostAhead")
        with self.subTest("a lane that stopped asking, and one-slot work, hold nothing back"):
            self.queue(first, {**gate, "seen": now - resources.PLACE_SECONDS - 1},
                       self.waiter("one-slot", ordinary=True, queuedAt=now - 60, seen=now))
            self.end(self.start("later"))
        with self.subTest("two exclusive requests, each with a holder from before it"):
            self.queue(first, second)
            self.end(self.start("later"))
            passed = [line for line in self.lines() if line["event"] == "admitted"][-1]["passedExclusive"]
            self.assertEqual([(each["label"], each["holder"]["label"]) for each in passed],
                             [("bench", "holder"), ("second", "holder")])
        with self.subTest("two exclusive requests, the first with none"):
            self.running_work(("newer", 700, None))
            self.queue(first, second)
            self.strictly_refused()
            self.queue(second)
            self.end(self.start("later"))

    def test_only_one_slot_work_passes_queued_exclusive_work(self):
        self.running_work(("holder", 4200, None))
        for name, kind in [("wide", {"width": 2}), ("whole-host", {"whole_host": True}), ("exclusive", {"exclusive": True})]:
            with self.subTest(name):
                self.queue(self.waiter("bench", queuedAt=time.time() - 3600))
                self.strictly_refused(**kind)

    def test_the_usual_limits_still_refuse_work_that_may_pass_queued_exclusive_work(self):
        """It is judged as if no exclusive request were queued, so the refusal names the limit that keeps it waiting."""
        os.environ["HEAVY_SETTLE_SECONDS"] = "0"
        self.start("holder", ago=4200)
        self.exclusive_asked("bench", ago=3600)
        def refused(kind, words, busy=10.0, level=1, **asked):
            with self.subTest(kind), patch.object(resources, "cpu_busy", return_value=(busy, 15.0)), \
                    patch.object(resources, "memory_level", return_value=level), contextlib.redirect_stderr(StringIO()):
                with self.assertRaisesRegex(TimeoutError, words), resources.Admission("later", timeout=0, **asked):
                    self.fail("admitted")
                line = self.lines()[-1]
                self.assertEqual(line["wait"]["refusals"], {kind: 1})
                self.assertNotIn("passedExclusive", line)
        refused("cpu", "over its CPU limit a Mac admits only its first job", busy=99.0)
        model = self.start("model run", model=True)
        refused("model", "the on-device model, one run at a time, is held by model run", model=True)
        # Both guaranteed slots are held now, so the next slot is one beyond them.
        refused("memory", "memory pressure", level=2)
        with patch.dict(os.environ, {"HEAVY_SETTLE_SECONDS": "3600"}): refused("settle", "HEAVY_SETTLE_SECONDS")
        with patch.object(resources, "memory_level", return_value=1): extra = self.start("extra")
        self.assertEqual([slot for slot, _fd in extra.descriptors], [2])
        refused("slots", "every slot up to")
        self.end(extra)
        self.end(model)

    def test_an_exclusive_request_that_ended_or_changed_identity_does_not_hold_heavy_work(self):
        queue = resources.slot_directory() / "exclusive-queue.json"
        self.hold(0)
        killed, _line = self.request_exclusive("killed")
        self.assertEqual([waiter["label"] for waiter in json.loads(queue.read_text())["waiters"]], ["killed"])
        # SIGKILL leaves its record behind.
        killed.kill()
        killed.wait()
        self.assertTrue(queue.exists())
        with contextlib.redirect_stderr(StringIO()), resources.Admission("heavy", timeout=0) as heavy:
            self.assertEqual([slot for slot, _fd in heavy.descriptors], [1])
        self.assertFalse(queue.exists())
        # A PID that now names another process: this one, which asked for nothing exclusive.
        queue.write_text(json.dumps({"vocaroEngineering": 1, "waiters": [{"identity": "reused", "pid": os.getpid(),
                                     "start": "Thu Jan  1 00:00:00 1970", "label": "reused"}]}))
        with contextlib.redirect_stderr(StringIO()), resources.Admission("heavy", timeout=0): pass
        self.assertFalse(queue.exists())

    def test_exclusive_requests_are_admitted_one_at_a_time_in_arrival_order(self):
        directory = resources.slot_directory()
        directory.mkdir(parents=True)
        running = os.fdopen(resources.take_slot(directory, 1)[1])
        self.addCleanup(running.close)
        # The second polls a hundred times as often, so it would usually take freed slots first.
        first, _line = self.request_exclusive("first", HEAVY_POLL_SECONDS="1")
        second, line = self.request_exclusive("second")
        self.assertIn("it waits behind exclusive work queued ahead of it: first", line)
        running.close()
        self.assertEqual(self.admitted(1), ["first"])
        # The second waits for the first job, which holds every slot. Fixed: a window in which nothing may happen,
        # which load can only make pass.
        time.sleep(0.2)
        self.assertEqual(self.admitted(1), ["first"])
        first.stdin.close()
        self.assertEqual(self.admitted(2), ["first", "second"])
        second.stdin.close()
        self.assertEqual((first.wait(timeout=stretched(30)), second.wait(timeout=stretched(30))), (0, 0))
        self.assertFalse((directory / "exclusive-queue.json").exists())

    def test_an_exclusive_request_that_times_out_or_is_stopped_leaves_the_queue(self):
        queue = resources.slot_directory() / "exclusive-queue.json"
        self.hold(0)
        real, queued = resources.Admission._attempt, []
        def attempt(admission):
            admitted = real(admission)
            queued.append([waiter["label"] for waiter in json.loads(queue.read_text())["waiters"]] if queue.exists() else [])
            return admitted
        self.addCleanup(processes._stops.clear)
        cases = [("timed out", TimeoutError, re.escape(f"exclusive work needs every slot up to {mine('HEAVY_SLOTS_MAX=3')} "
                                                       "free, and 1 is busy"), 0),
                 ("stopped", processes.Interrupted, "while waiting for admission", 60)]
        for label, failure, reason, timeout in cases:
            with self.subTest(label), patch.object(resources.Admission, "_attempt", attempt), contextlib.redirect_stderr(StringIO()):
                queued.clear()
                if failure is processes.Interrupted: processes.request_stop(signal.SIGTERM)
                with self.assertRaisesRegex(failure, reason):
                    with resources.Admission(label, exclusive=True, timeout=timeout): self.fail("admitted")
                processes._stops.clear()
                # It waited in the queue, and left it.
                self.assertEqual(queued, [[label]])
                self.assertFalse(queue.exists())
                with resources.Admission("heavy", timeout=0): pass


class WholeHostTests(QueuedRequests):
    def test_a_waiting_whole_host_lane_keeps_every_slot_from_later_heavy_work_until_they_drain(self):
        """historical issue 174: a whole-host lane waiting for the guaranteed slots held nothing, so heavy jobs started
        one after another, each taking the slot the last freed, kept one busy for good and the gate waited until its
        limit. Then the guaranteed slots drained toward it while later heavy work went on beyond them; since the
        owner's decision of 2026-12-13 it keeps every slot, since it runs alone, and later work may only backfill
        (vocaro/queuekeeper#536, #533)."""
        directory = resources.slot_directory()
        directory.mkdir(parents=True)
        os.environ["HEAVY_SETTLE_SECONDS"] = "0"
        # Heavy work already running when the gate asks.
        running = os.fdopen(resources.take_slot(directory, 1)[1])
        self.addCleanup(running.close)
        gate, line = self.request("gate", whole_host=True)
        self.assertIn("a whole-host lane needs every guaranteed slot (HEAVY_SLOTS=2) free, and 1 is busy", line)
        kept = ("every slot is kept for a whole-host lane queued ahead of it: gate; it may not backfill, since only a "
                "`qk run` lane with timing history on this Mac may, and this request has none")
        # The regression: a guaranteed slot is free, and a later heavy request no longer takes it. Before, it took
        # slot 1 here, the next took slot 0 once the first job freed it, and so on for as long as heavy work came.
        with patch.dict(os.environ, {"HEAVY_SLOTS_MAX": "2"}), contextlib.redirect_stderr(StringIO()) as error, \
                self.assertRaisesRegex(TimeoutError, re.escape(kept)):
            with resources.Admission("tests", timeout=0): self.fail("took a guaranteed slot the gate waits for")
        # A loaded host may take a second over the attempt (#15).
        self.assertRegex(error.getvalue(), r"heavy: waiting \(\d+s\): every slot is kept")
        # The gate waits in the queue, which a whole-host request joins as an exclusive one does.
        queued = json.loads((directory / resources.QUEUE).read_text())["waiters"]
        self.assertEqual([(waiter["label"], waiter["wholeHost"]) for waiter in queued], [("gate", True)])
        # Nor does it take a slot beyond them, however much spare capacity the host shows: the gate waits for those too.
        with patch.object(resources, "cpu_busy", return_value=(10.0, 15.0)), \
                patch.object(resources, "memory_level", return_value=1), contextlib.redirect_stderr(StringIO()), \
                self.assertRaisesRegex(TimeoutError, re.escape(kept)):
            with resources.Admission("tests", timeout=0): self.fail("took a slot beyond the guaranteed ones")
        # The job running when the gate asked ends, and the gate is admitted alone.
        running.close()
        self.assertEqual(self.admitted(1), ["gate"])
        gate.stdin.close()
        self.assertEqual(gate.wait(timeout=stretched(30)), 0)
        self.assertFalse((directory / resources.QUEUE).exists())
        # The log counts those refusals as the whole-host lane's.
        self.assertEqual(self.withdrawn(), ["wholeHost", "wholeHost"])
        # With every guaranteed slot busy too, a heavy request waits behind the lane all the same.
        self.hold(0, 1)
        self.queue(self.waiter("gate", wholeHost=True, seen=time.time()))
        with patch.dict(os.environ, {"HEAVY_SLOTS_MAX": "2"}), contextlib.redirect_stderr(StringIO()), \
                self.assertRaisesRegex(TimeoutError, re.escape(kept)):
            with resources.Admission("tests", timeout=0): self.fail("admitted")
        self.assertEqual(self.withdrawn()[-1], "wholeHost")

    def test_a_whole_host_lane_waits_for_work_beyond_the_guaranteed_slots_and_keeps_every_slot_meanwhile(self):
        """vocaro/queuekeeper#536: a whole-host lane started once the guaranteed slots were free, beside one-slot work
        still running beyond them (56 of 200 gate starts, 629 min of overlap). Now it waits for those slots too, and
        while it waits it keeps every slot, not only the guaranteed ones, from later work that may not backfill (#533).
        A wide lane queued ahead keeps the guaranteed slots only, as before (#494)."""
        os.environ["HEAVY_SETTLE_SECONDS"] = "0"
        resources.slot_directory().mkdir(parents=True, exist_ok=True)
        beyond = resources.take_slot(resources.slot_directory(), 3, start=2)[1]
        os.write(beyond, b"other holder\n")
        refused = ("a whole-host lane runs alone, so it needs every slot beyond the guaranteed ones up to "
                   f"{mine('HEAVY_SLOTS_MAX=3')} free too, and 1 is busy")
        with contextlib.redirect_stderr(StringIO()) as error, self.assertRaisesRegex(TimeoutError, re.escape(refused)):
            with resources.Admission("gate", whole_host=True, timeout=0): self.fail("admitted beside work beyond them")
        self.assertIn(refused, error.getvalue())
        (line,) = [line for line in self.lines() if line["event"] == "withdrawn"]
        self.assertEqual(line["wait"]["blockers"], {"extraSlots": 1})
        # Once that work ends it is admitted, with the guaranteed slots and nothing beside it.
        os.close(beyond)
        with contextlib.redirect_stderr(StringIO()), resources.Admission("gate", whole_host=True, timeout=0) as gate:
            self.assertEqual([slot for slot, _fd in gate.descriptors], [0, 1])
        # While it waits, a later one-slot request with no timing history, as `qk admit`, takes no slot at all.
        self.queue(self.waiter("gate", wholeHost=True, seen=time.time()))
        with contextlib.redirect_stderr(StringIO()), self.assertRaisesRegex(TimeoutError, re.escape(
                "every slot is kept for a whole-host lane queued ahead of it: gate; it may not backfill, since only a "
                "`qk run` lane with timing history on this Mac may, and this request has none")):
            with resources.Admission("tests", timeout=0): self.fail("admitted ahead of the gate")
        self.assertEqual(self.lines()[-1]["wait"]["blockers"], {"wholeHostAhead": 1})
        # A wide lane queued ahead keeps the guaranteed slots only: the slot beyond them is open as before.
        self.queue(self.waiter("wide", wholeHost=True, width=2, seen=time.time()))
        # The extra slot may open only under normal memory pressure, including on a busy test host.
        with patch.object(resources, "memory_level", return_value=1), contextlib.redirect_stderr(StringIO()), \
                resources.Admission("tests", timeout=0) as beside:
            self.assertEqual([slot for slot, _fd in beside.descriptors], [2])
            # A wide lane below the guaranteed slots, which is no whole-host lane, starts beside work beyond them as
            # before: it does not run alone.
            (resources.slot_directory() / resources.QUEUE).unlink()
            with patch.dict(os.environ, {"HEAVY_SLOTS_MAX": "4"}), contextlib.redirect_stderr(StringIO()):
                os.environ.pop(resources.TOKEN)
                with resources.Admission("wide", width=2, timeout=0) as wide:
                    self.assertEqual((wide.wide, [slot for slot, _fd in wide.descriptors]), (2, [0, 1]))

    def test_whole_host_and_exclusive_requests_are_admitted_in_arrival_order(self):
        """A whole-host request queued ahead holds back the exclusive and whole-host requests behind it, and an
        exclusive request queued ahead holds back a whole-host one, as it does every other request."""
        whole, exclusive = self.waiter("ExampleLibrary gate", wholeHost=True, seen=time.time()), self.waiter("bench")
        behind_whole = "it waits behind a whole-host lane queued ahead of it: ExampleLibrary gate"
        cases = [([whole], {"whole_host": True}, behind_whole), ([whole], {"exclusive": True}, behind_whole),
                 ([exclusive], {"whole_host": True}, "it waits behind exclusive work queued ahead of it: bench"),
                 # Heavy work behind a whole-host request takes no slot, beyond the guaranteed ones either, unless it
                 # backfills (vocaro/queuekeeper#536, #533).
                 ([whole, exclusive], {}, "every slot is kept for a whole-host lane queued ahead of it: ExampleLibrary gate"),
                 ([exclusive, whole], {}, "it waits behind exclusive work queued ahead of it: bench")]
        for waiters, kind, reason in cases:
            with self.subTest(waiters=[waiter["label"] for waiter in waiters], **kind), contextlib.redirect_stderr(StringIO()):
                queue = self.queue(*waiters)
                with self.assertRaisesRegex(TimeoutError, re.escape(reason)):
                    with resources.Admission("asked", timeout=0, **kind): self.fail("admitted")
                # The request behind left the queue; those ahead keep their places.
                self.assertEqual(json.loads(queue.read_text())["waiters"], waiters)
        self.assertEqual(self.withdrawn(), ["wholeHost", "wholeHost", "exclusive", "wholeHost", "exclusive"])

    def test_a_whole_host_request_that_ended_or_stopped_asking_holds_nothing_back(self):
        """A dead waiter must not leave the host blocked: a whole-host request whose process ended is dropped, as
        an exclusive one is, and one whose process has not asked within HEAVY_PLACE_SECONDS holds nothing back."""
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        dead = {**self.waiter("dead gate", wholeHost=True, seen=time.time()), "pid": process.pid,
                "start": resources.process_start(process.pid)}
        process.kill()
        process.wait()
        stale = self.waiter("away gate", wholeHost=True, seen=time.time() - resources.PLACE_SECONDS - 1)
        fresh = self.waiter("waiting gate", wholeHost=True, seen=time.time())
        unseen = self.waiter("unseen gate", wholeHost=True)
        with patch.dict(os.environ, {"HEAVY_SLOTS_MAX": "2"}), contextlib.redirect_stderr(StringIO()):
            # The negative control: one that asks holds the guaranteed slots back.
            queue = self.queue(fresh)
            with self.assertRaisesRegex(TimeoutError, "kept for a whole-host lane queued ahead of it: waiting gate"):
                with resources.Admission("tests", timeout=0): self.fail("admitted")
            self.queue(dead)
            with resources.Admission("tests", timeout=0) as admitted:
                self.assertEqual([slot for slot, _fd in admitted.descriptors], [0])
            self.assertFalse(queue.exists())
            for waiter in [stale, unseen]:
                with self.subTest(waiter["label"]):
                    self.queue(waiter)
                    with resources.Admission("tests", timeout=0) as admitted:
                        self.assertEqual([slot for slot, _fd in admitted.descriptors], [0])
                    # It keeps its place: its process runs, and may ask again.
                    self.assertEqual(json.loads(queue.read_text())["waiters"], [waiter])
            # One that stopped asking holds back no exclusive request either; one that asks, behind it, does.
            self.queue(stale, fresh)
            with self.assertRaisesRegex(TimeoutError, "behind a whole-host lane queued ahead of it: waiting gate"):
                with resources.Admission("bench", exclusive=True, timeout=0): self.fail("admitted")
            self.queue(stale)
            with resources.Admission("bench", exclusive=True, timeout=0) as admitted:
                self.assertEqual([slot for slot, _fd in admitted.descriptors], [0, 1])
            self.assertEqual(json.loads(queue.read_text())["waiters"], [stale])
            # HEAVY_PLACE_SECONDS sets how long one holds work back after it last asked.
            with patch.dict(os.environ, {"HEAVY_PLACE_SECONDS": str(10 * resources.PLACE_SECONDS)}), \
                    self.assertRaisesRegex(TimeoutError, "kept for a whole-host lane queued ahead of it: away gate"):
                with resources.Admission("tests", timeout=0): self.fail("admitted")

    def test_a_whole_host_place_said_to_wait_still_is_admitted_before_a_later_one_when_the_slots_free(self):
        """vocaro/queuekeeper#160: a gate offered to the Macs was away from this Mac's queue for about 260 s of each
        cycle, longer than HEAVY_PLACE_SECONDS, so its place held nothing back when the slots were freed and a gate
        that arrived 42 minutes after it was admitted. A place whose caller says that its work still waits
        (Place.still_waiting, as Place.kept does every 60 s) holds the later gate back however long it is away."""
        clock = [time.time()]
        def gate(label, place, slots=None):
            asked = resources.Admission(label, whole_host=True, place=place, timeout=0)
            if slots is None:
                with self.assertRaises(TimeoutError) as refused:
                    with asked: self.fail("admitted")
                return str(refused.exception)
            with asked as admitted: self.assertEqual([slot for slot, _fd in admitted.descriptors], slots)
        for said in (False, True):
            with self.subTest(said=said), patch.object(resources.time, "time", side_effect=lambda: clock[0]), \
                    contextlib.redirect_stderr(StringIO()):
                older, later = resources.Place(), resources.Place()
                older.started, later.started = clock[0] - 2400, clock[0] - 60
                directory = resources.slot_directory()
                directory.mkdir(parents=True, exist_ok=True)
                queue = directory / resources.QUEUE
                # A gate runs here, holding both guaranteed slots.
                running = [os.fdopen(resources.take_slot(directory, 2)[1]) for _slot in range(2)]
                for held in running: self.addCleanup(held.close)
                self.assertIn("a whole-host lane needs every guaranteed slot", gate("older gate", older))
                asked = clock[0]
                # It offers itself to another Mac, which declines it 260 s later, saying meanwhile that it waits.
                for _minute in range(4):
                    clock[0] += 60
                    if said: older.still_waiting()
                clock[0] += 10
                # The slots are freed, and the later gate is the one asking.
                for held in running: held.close()
                if not said:
                    # The negative control, and the fault: nothing said that the older gate still waited.
                    self.assertEqual(json.loads(queue.read_text())["waiters"][0]["seen"], asked)
                    gate("later gate", later, slots=[0, 1])
                else:
                    self.assertEqual([(waiter["label"], waiter["seen"], waiter["asked"])
                                      for waiter in json.loads(queue.read_text())["waiters"]],
                                     [("older gate", asked + 240, asked)])
                    self.assertIn("it waits behind a whole-host lane queued ahead of it: older gate", gate("later gate", later))
                    clock[0] += 10
                    # It returns from the offer and asks: admitted, ahead of the later gate, which keeps its place.
                    with resources.Admission("older gate", whole_host=True, place=older, timeout=0) as admitted:
                        self.assertEqual([slot for slot, _fd in admitted.descriptors], [0, 1])
                        self.assertEqual([waiter["label"] for waiter in json.loads(queue.read_text())["waiters"]],
                                         ["later gate"])
                    gate("later gate", later, slots=[0, 1])
                for place in (older, later): place.leave()
                self.assertFalse(queue.exists())

    def test_an_attempt_records_that_a_place_said_to_wait_still_asks_again(self):
        """`asked` says when a place said to wait still last asked, for `qk admissions now`; its next attempt asks
        now, and removes it."""
        place = resources.Place()
        directory = resources.slot_directory()
        directory.mkdir(parents=True)
        running = os.fdopen(resources.take_slot(directory, 1)[1])
        self.addCleanup(running.close)
        with contextlib.redirect_stderr(StringIO()):
            queue = directory / resources.QUEUE
            for _attempt in range(2):
                with self.assertRaises(TimeoutError):
                    with resources.Admission("older gate", whole_host=True, place=place, timeout=0): self.fail("admitted")
                found, = json.loads(queue.read_text())["waiters"]
                self.assertNotIn("asked", found)
                place.still_waiting()
                kept, = json.loads(queue.read_text())["waiters"]
                self.assertEqual(kept["asked"], found["seen"])
                # Said again, it still names the attempt, not the last saying.
                place.still_waiting()
                self.assertEqual(json.loads(queue.read_text())["waiters"][0]["asked"], found["seen"])
        place.leave()

    def test_a_place_is_kept_only_while_its_work_is_said_to_be_unplaced(self):
        """Place.kept says that the work still waits only while its caller says no Mac has taken it (#160). Once another
        Mac has taken the lane the place holds nothing back at once (#494). Where its placement cannot be told nothing
        more is said, so the place stops holding later work back HEAVY_PLACE_SECONDS after it last asked. It keeps
        its arrival in both cases. A place whose process has ended is dropped whatever it said."""
        place = resources.Place()
        away = time.time() - resources.PLACE_SECONDS - 80
        stale = {**self.waiter("away gate", wholeHost=True, seen=away), "identity": place.identity}
        with contextlib.redirect_stderr(StringIO()):
            # Unplaced: said at once here, every 60 s by default.
            queue, said, real = self.queue(stale), threading.Event(), place.still_waiting
            with patch.object(place, "still_waiting", side_effect=lambda: (real(), said.set())), \
                    place.kept(lambda: True, every=0.001):
                self.assertTrue(said.wait(30))
            found, = json.loads(queue.read_text())["waiters"]
            self.assertEqual(found["asked"], away)
            self.assertLess(time.time() - found["seen"], resources.PLACE_SECONDS)
            with self.assertRaisesRegex(TimeoutError, "behind a whole-host lane queued ahead of it: away gate"):
                with resources.Admission("later gate", whole_host=True, timeout=0): self.fail("admitted")
            # Taken by another Mac, or unknown: the keeper asks once and ends, having said nothing.
            for answer, left in ((False, {**stale, "seen": 0, "asked": away}), (None, stale)):
                with self.subTest(unplaced=answer):
                    self.queue(stale)
                    asked = threading.Event()
                    with patch.object(place, "still_waiting") as told:
                        with place.kept(lambda: (asked.set(), answer)[1], every=0.001):
                            self.assertTrue(asked.wait(30))
                        told.assert_not_called()
                    with resources.Admission("later gate", whole_host=True, timeout=0) as admitted:
                        self.assertEqual([slot for slot, _fd in admitted.descriptors], [0, 1])
                    self.assertEqual(json.loads(queue.read_text())["waiters"], [left])
            # A place that asked just now: work another Mac started frees the slots here at once, though the next
            # renewal is a minute away, and work whose placement cannot be told goes on holding them until it lapses.
            for answer in (False, None):
                with self.subTest(fresh=answer), patch.object(resources, "TAKEN_POLL", 0.001):
                    fresh = {**stale, "seen": time.time()}
                    self.queue(fresh)
                    asked = threading.Event()
                    with place.kept(lambda: (asked.set(), answer)[1], every=60):
                        self.assertTrue(asked.wait(30))
                    later = resources.Admission("later gate", whole_host=True, timeout=0)
                    if answer is None:
                        with self.assertRaisesRegex(TimeoutError, "queued ahead of it: away gate"):
                            with later: self.fail("admitted")
                        continue
                    with later as admitted: self.assertEqual([slot for slot, _fd in admitted.descriptors], [0, 1])
                    # Handed back, it keeps its arrival and holds later work back from its next attempt.
                    place.still_waiting()
                    with self.assertRaisesRegex(TimeoutError, "queued ahead of it: away gate"):
                        with resources.Admission("later gate", whole_host=True, timeout=0): self.fail("admitted")
            # Its process ended while it was said to wait: dropped, and what a keeper says later puts nothing back.
            process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            dead = {**stale, "pid": process.pid, "start": resources.process_start(process.pid), "seen": time.time(),
                    "asked": away}
            process.kill()
            process.wait()
            self.queue(dead)
            with resources.Admission("later gate", whole_host=True, timeout=0) as admitted:
                self.assertEqual([slot for slot, _fd in admitted.descriptors], [0, 1])
            self.assertFalse(queue.exists())
            place.still_waiting()
            self.assertFalse(queue.exists())
            # Nor does it put back a place that left the queue, admitted or not.
            self.queue(self.waiter("another gate", wholeHost=True, seen=away))
            place.still_waiting()
            self.assertEqual([waiter["label"] for waiter in json.loads(queue.read_text())["waiters"]], ["another gate"])

    def test_the_capacity_reading_keeps_the_guaranteed_slots_for_a_whole_host_request_as_admission_does(self):
        """offload_host.capacity, which queuekeeper reads before it offers work to a Mac (remote.spare), applies admission's
        rule for a queued whole-host request: one whose process runs and asked within
        HEAVY_PLACE_SECONDS keeps the guaranteed slots, while a dead, stale or unseen one, one behind exclusive
        work, the asking work's own place and one that waits for a stranded guaranteed slot keep nothing."""
        from queuekeeper import offload_host, remote
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        ended = (process.pid, resources.process_start(process.pid))
        process.kill()
        process.wait()
        dead = {**self.waiter("dead gate", wholeHost=True, seen=time.time()), "pid": ended[0], "start": ended[1]}
        stale = self.waiter("away gate", wholeHost=True, seen=time.time() - resources.PLACE_SECONDS - 1)
        fresh = self.waiter("waiting gate", wholeHost=True, seen=time.time())
        unseen = self.waiter("unseen gate", wholeHost=True)
        exclusive = self.waiter("bench")
        guard = resources.guard_path(os.environ)
        def stranded(slot):
            """An uncertain guard entry whose owner, this process, still runs, named by that slot's file as its last
            holder: one whose owner has ended holds nothing, since admission frees it (vocaro/queuekeeper#23)."""
            guard.write_text(json.dumps({"vocaroEngineering": 1, "owners": {"gone": {
                "pid": os.getpid(), "start": resources.process_start(os.getpid()), "label": "stranded",
                "exclusive": False, "uncertain": True}}}))
            (resources.slot_directory() / f"slot{slot}").write_text(f"{os.getpid()} gone stranded\n")
        cases = [("one that asks", [fresh], None, "waiting gate"), ("its process ended", [dead], None, None),
                 ("it stopped asking", [stale], None, None), ("it never asked", [unseen], None, None),
                 ("behind one that stopped asking", [stale, fresh], None, "waiting gate"),
                 ("behind exclusive work", [exclusive, fresh], None, None),
                 ("the work's own place", [fresh], fresh["identity"], None),
                 ("behind the work's own place", [stale, fresh], stale["identity"], None),
                 ("beside a stranded guaranteed slot", [fresh], None, None),
                 ("beside a stranded slot beyond them", [fresh], None, "waiting gate")]
        with patch.dict(os.environ, {"HEAVY_SLOTS_MAX": "2"}), contextlib.redirect_stderr(StringIO()):
            for name, waiters, own, kept in cases:
                with self.subTest(name):
                    guard.unlink(missing_ok=True)
                    for slot in range(3): (resources.slot_directory() / f"slot{slot}").unlink(missing_ok=True)
                    os.environ["HEAVY_SLOTS_MAX"] = "3" if "stranded" in name else "2"
                    if "stranded" in name: stranded(0 if "guaranteed" in name else 2)
                    self.queue(*waiters)
                    self.assertEqual(offload_host.capacity(own=own)["kept"], kept)
                    # Admission's side of behind exclusive work and of stranded entries has tests of its own.
                    if own is None and "stranded" not in name and "exclusive" not in name:
                        # Admission agrees: a lighter lane is refused exactly when the reading says the slots are kept.
                        if kept is None:
                            with resources.Admission("tests", timeout=0): pass
                        else:
                            with self.assertRaisesRegex(TimeoutError, f"kept for a whole-host lane queued ahead of it: {kept}"):
                                with resources.Admission("tests", timeout=0): self.fail("admitted")
            guard.unlink()
            os.environ["HEAVY_SLOTS_MAX"] = "2"
            # HEAVY_PLACE_SECONDS sets how long one keeps them after it last asked, here as in admission.
            self.queue(stale)
            with patch.dict(os.environ, {"HEAVY_PLACE_SECONDS": str(10 * resources.PLACE_SECONDS)}):
                self.assertEqual(offload_host.capacity()["kept"], "away gate")
            # So queuekeeper offers a lighter lane no Mac whose slots are kept: a whole-host lane keeps every one
            # (vocaro/queuekeeper#536).
            self.queue(fresh)
            read = {**offload_host.capacity(), "load": 0.0, "screen": None}
            self.assertIs(read["keptAll"], True)
            self.assertEqual(remote.spare(read, "this Mac"), "every slot of this Mac is kept for a whole-host lane "
                             "queued ahead: waiting gate")
            self.queue(stale)
            self.assertIsNone(remote.spare({**offload_host.capacity(), "load": 0.0, "screen": None}, "this Mac"))

    def test_the_capacity_reading_reports_exclusive_work_queued_ahead_as_admission_holds_it(self):
        """offload_host.capacity reports a live exclusive request queued ahead (queuedExclusive), behind which
        admission holds every later request, so that queuekeeper offers no lane to that Mac. One
        whose process ended, and one queued beside a stranded entry counted as any slot, hold nothing back (#89);
        one behind a whole-host request that asks is that request's, which keeps the guaranteed slots instead."""
        from queuekeeper import offload_host, remote
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        ended = (process.pid, resources.process_start(process.pid))
        process.kill()
        process.wait()
        live = self.waiter("bench")
        dead = {**self.waiter("dead bench"), "pid": ended[0], "start": ended[1]}
        fresh = self.waiter("waiting gate", wholeHost=True, seen=time.time())
        stale = self.waiter("away gate", wholeHost=True, seen=time.time() - resources.PLACE_SECONDS - 1)
        guard = resources.guard_path(os.environ)
        def stranded(slot):
            """An uncertain guard entry whose owner, this process, still runs, named by that slot's file as its last
            holder: one whose owner has ended holds nothing, since admission frees it (vocaro/queuekeeper#23)."""
            guard.write_text(json.dumps({"vocaroEngineering": 1, "owners": {"gone": {
                "pid": os.getpid(), "start": resources.process_start(os.getpid()), "label": "stranded",
                "exclusive": False, "uncertain": True}}}))
            (resources.slot_directory() / f"slot{slot}").write_text(f"{os.getpid()} gone stranded\n")
        # (name, queue, stranded slot, queuedExclusive, kept)
        cases = [("one whose process runs", [live], None, "bench", None),
                 ("its process ended", [dead], None, None, None),
                 ("behind a dead one", [dead, live], None, "bench", None),
                 ("behind one that stopped asking", [stale, live], None, "bench", None),
                 ("behind one that asks", [fresh, live], None, None, "waiting gate"),
                 ("beside a stranded guaranteed slot", [live], 0, None, None),
                 ("beside a stranded slot beyond them", [live], 2, None, None),
                 ("nothing queued", [], None, None, None)]
        with patch.dict(os.environ, {"HEAVY_SLOTS_MAX": "3"}), contextlib.redirect_stderr(StringIO()):
            self.queue(live)
            with patch.object(offload_host, "cpu_busy", return_value=10) as cpu:
                diagnostic = offload_host.capacity(diagnostic=True)
            cpu.assert_called_once_with(resources.slot_directory(), record=False)
            self.assertEqual(diagnostic["queuedExclusive"], f"PID {live['pid']}")
            self.assertEqual(diagnostic["blockers"], [{"state": "queued", "kind": "exclusive", "pid": live["pid"],
                                                       "identity": live["identity"], "processStart": live["start"]}])
            for name, waiters, slot, queued, kept in cases:
                with self.subTest(name):
                    guard.unlink(missing_ok=True)
                    for each in range(3): (resources.slot_directory() / f"slot{each}").unlink(missing_ok=True)
                    if slot is not None: stranded(slot)
                    self.queue(*waiters)
                    read = offload_host.capacity()
                    self.assertEqual((read["queuedExclusive"], read["kept"]), (queued, kept))
                    read = {**read, "load": 0.0, "screen": None}
                    for need in [{}, {"whole_host": True}, {"exclusive": True}]:
                        refused = remote.spare(read, "this Mac", **need)
                        if queued is not None:
                            # queuekeeper offers that Mac no lane of any kind.
                            self.assertEqual(refused, "exclusive work is queued ahead on this Mac: bench", need)
                        elif kept is None:
                            self.assertIsNone(refused, need)
                    # Admission's side of stranded entries, which its recovery may remove, has tests of its own.
                    if slot is None:
                        # Admission agrees: a lighter lane is refused exactly when the reading names the request.
                        if queued is not None:
                            held = f"it waits behind exclusive work queued ahead of it: {queued}"
                            with self.assertRaisesRegex(TimeoutError, held):
                                with resources.Admission("tests", timeout=0): self.fail("admitted")
                        elif kept is None:
                            with resources.Admission("tests", timeout=0): pass

    def test_the_capacity_reading_withholds_a_slot_beyond_the_guaranteed_ones_as_admission_does(self):
        """While the guaranteed slots are kept for a wide request queued ahead, admission takes a slot beyond
        them only once the Mac has settled since its last admission and while its memory pressure is normal
        (_extra_refusal); offload_host.capacity reports both, and remote.spare refuses that slot by the same rule,
        so the reading and admission agree. A whole-host request keeps every slot (vocaro/queuekeeper#536)."""
        from queuekeeper import offload_host, remote
        directory = resources.slot_directory()
        held = "the guaranteed slots of this Mac are kept for a whole-host lane queued ahead: waiting gate, and "
        # (name, HEAVY_SETTLE_SECONDS, whether a slot was taken just now, memory level, spare's refusal, admission's)
        cases = [("settled, under normal pressure", "0", True, 1, None, None),
                 ("never admitted, under normal pressure", "3600", False, 1, None, None),
                 ("within the settle time", "3600", True, 1,
                  held + "the CPU of this Mac does not yet show the job admitted {since}s ago, within HEAVY_SETTLE_SECONDS=3600",
                  "s ago, within HEAVY_SETTLE_SECONDS=3600"),
                 ("under warning pressure", "0", True, 2, held + "on this Mac memory pressure is level 2 (warning), not 1 (normal)",
                  "memory pressure is level 2 (warning), not 1 (normal)"),
                 ("under critical pressure", "0", False, 4,
                  held + "on this Mac memory pressure is level 4 (critical), not 1 (normal)",
                  "memory pressure is level 4 (critical), not 1 (normal)"),
                 ("with pressure unread", "0", False, None,
                  held + "on this Mac memory pressure, which must be level 1 (normal), cannot be read",
                  "memory pressure, which must be level 1 (normal), cannot be read")]
        with patch.object(resources, "cpu_busy", return_value=(10.0, 15.0)), contextlib.redirect_stderr(StringIO()):
            for name, settle, recent, level, refused, reason in cases:
                with self.subTest(name), patch.dict(os.environ, {"HEAVY_SETTLE_SECONDS": settle}), \
                        patch.object(resources, "memory_level", return_value=level), \
                        patch.object(offload_host, "memory_level", return_value=level):
                    directory.mkdir(parents=True, exist_ok=True)
                    for slot in range(3): (directory / f"slot{slot}").unlink(missing_ok=True)
                    # A holder that took a slot and has ended, as admission's last admission is read.
                    if recent: (directory / "slot0").write_text("1 ended holder\n")
                    self.queue(self.waiter("waiting gate", wholeHost=True, width=2, seen=time.time()))
                    read = offload_host.capacity()
                    self.assertIs(read["keptAll"], False)
                    self.assertEqual((read["kept"], read["settle"], read["memory"]), ("waiting gate", float(settle), level))
                    self.assertEqual(read["sinceAdmission"] is None, not recent)
                    # The seconds are the reading's own, which a slow host may make more than 0 (#15).
                    expected = refused and refused.replace("{since}", str(int(read["sinceAdmission"] or 0)))
                    self.assertEqual(remote.spare({**read, "screen": None}, "this Mac"), expected)
                    # Admission agrees: it takes the slot beyond them exactly when the reading finds it spare.
                    if refused is None:
                        with resources.Admission("tests", timeout=0) as admitted:
                            self.assertEqual([slot for slot, _fd in admitted.descriptors], [2])
                    else:
                        with self.assertRaisesRegex(TimeoutError, "kept for a whole-host lane queued ahead of it: "
                                                    f"waiting gate; and .*{re.escape(reason)}"):
                            with resources.Admission("tests", timeout=0): self.fail("admitted")
                    # A guaranteed slot is spare whatever the settle time or memory pressure, here as in admission.
                    self.queue()
                    self.assertIsNone(remote.spare({**offload_host.capacity(), "screen": None}, "this Mac"))
                    with resources.Admission("tests", timeout=0) as admitted:
                        self.assertEqual([slot for slot, _fd in admitted.descriptors], [0])

    def test_a_whole_host_request_keeps_its_place_across_waits_until_it_leaves(self):
        """resources.Place: work that alternates between this Mac's waits and offers to another Mac keeps one place
        in arrival order, and leaves it once it no longer waits here; a stop takes it out at once."""
        queue = resources.slot_directory() / resources.QUEUE
        self.hold(0)
        place = resources.Place()
        places = lambda: [waiter["label"] for waiter in json.loads(queue.read_text())["waiters"]] if queue.exists() else []
        with contextlib.redirect_stderr(StringIO()):
            with self.assertRaisesRegex(TimeoutError, "a whole-host lane needs every guaranteed slot"):
                with resources.Admission("gate", whole_host=True, timeout=0, place=place): self.fail("admitted")
            (kept,) = json.loads(queue.read_text())["waiters"]
            self.assertEqual((kept["identity"], kept["label"], kept["wholeHost"]), (place.identity, "gate", True))
            # Another whole-host request comes meanwhile, and stays behind it at its next wait.
            self.queue(kept, self.waiter("later gate", wholeHost=True, seen=time.time()))
            with self.assertRaisesRegex(TimeoutError, "a whole-host lane needs every guaranteed slot"):
                with resources.Admission("gate", whole_host=True, timeout=0, place=place): self.fail("admitted")
            self.assertEqual(places(), ["gate", "later gate"])
            # Without a place, a wait that times out leaves the queue, as before.
            with self.assertRaisesRegex(TimeoutError, "behind a whole-host lane queued ahead of it: gate"):
                with resources.Admission("third gate", whole_host=True, timeout=0): self.fail("admitted")
            self.assertEqual(places(), ["gate", "later gate"])
            place.leave()
            self.assertEqual(places(), ["later gate"])
            place.leave()
            self.assertEqual(places(), ["later gate"])
            queue.unlink()
            # A stop takes a place out at once.
            self.addCleanup(processes._stops.clear)
            processes.request_stop(signal.SIGTERM)
            with self.assertRaisesRegex(processes.Interrupted, "while waiting for admission"):
                with resources.Admission("gate", whole_host=True, timeout=60, place=place): self.fail("admitted")
            processes._stops.clear()
            self.assertEqual(places(), [])
            # qk run's admission here keeps a place, and leaves it once it no longer waits here, admitted or not.
            left = []
            class Recorded(resources.Place):
                def leave(self):
                    left.append(places())
                    super().leave()
            # One that waits out its time is BUSY, not raised: nothing ran (#268).
            with patch.object(resources, "Place", Recorded), contextlib.ExitStack() as stack, \
                    patch("sys.stderr", new_callable=StringIO) as said:
                self.assertEqual(cli.admitted_here(stack, "gate", "gate", 0, whole_host=True), resources.BUSY)
            self.assertIn("queuekeeper: gate not run on this Mac", said.getvalue())
            self.assertIn("every guaranteed slot", said.getvalue())
            self.assertEqual((left, places()), ([["gate"]], []))


class BackfillTests(QueuedRequests):
    @contextlib.contextmanager
    def backfill_setup(self, holder_seconds, holder_history=True):
        """A holder of slot 0 in this process, whose lane usually takes holder_seconds, and a whole-host lane queued
        ahead waiting for it: the lane is expected to start once the holder ends."""
        os.environ["HEAVY_SETTLE_SECONDS"] = "0"
        if holder_history:
            for at in range(30, 35): lane_timing.record("ExampleProject", "build", holder_seconds, at=at)
        with contextlib.redirect_stderr(StringIO()), resources.Admission(
                "ExampleProject build", timeout=0, timing_lane={"project": "ExampleProject", "lane": "build"}), \
                patch.dict(os.environ):
            os.environ.pop(resources.TOKEN)
            gate = self.waiter("ExampleLibrary gate", wholeHost=True, seen=time.time())
            self.queue(gate)
            yield gate

    def test_a_short_lane_backfills_a_slot_kept_for_a_waiting_whole_host_lane_and_a_long_one_does_not(self):
        """vocaro/queuekeeper#533: 40 of the 48 one-slot requests held back by a waiting gate then held their slot for
        at most 5 minutes. A later `qk run` lane whose usual time on this Mac, with a margin, ends before every held slot
        is expected free backfills one; a longer lane, or one with too few passing runs, waits behind the gate."""
        with self.backfill_setup(1000) as gate:
            for at in range(30, 35):
                lane_timing.record("ExampleProject", "check", 60, at=at)
                lane_timing.record("ExampleProject", "suite", 900, at=at)
            cases = [("check", None),
                     ("suite", "it may not backfill, since its usual time here, 15m00s, and a margin of 3m45s end after "),
                     ("unrecorded", "it may not backfill, since its lane has too few passing runs on this Mac to say when it ends")]
            for lane, refusal in cases:
                with self.subTest(lane), contextlib.redirect_stderr(StringIO()):
                    asked = resources.Admission(f"ExampleProject {lane}", timeout=0,
                                                timing_lane={"project": "ExampleProject", "lane": lane})
                    if refusal is None:
                        with asked:
                            # The free guaranteed slot the gate waits for, which the lane is expected to give back first.
                            self.assertEqual([slot for slot, _fd in asked.descriptors], [1])
                        admitted, ended = [line for line in self.lines() if line["identity"] == asked.identity]
                        self.assertEqual((admitted["backfill"]["expectedSeconds"], admitted["backfill"]["marginSeconds"],
                                          admitted["backfill"]["beside"]), (60, 60, "ExampleLibrary gate"))
                        self.assertEqual(ended["backfill"]["overrunSeconds"], 0)
                        self.assertEqual(admitted["backfill"]["gateId"], gate["identity"])
                        self.assertEqual(admitted["backfill"]["otherHolders"], [self.lines()[0]["identity"]])
                        continue
                    with self.assertRaisesRegex(TimeoutError, re.escape("every slot is kept for a whole-host lane queued "
                                                                        f"ahead of it: ExampleLibrary gate; {refusal}")):
                        with asked: self.fail("backfilled")

    def test_a_refused_backfill_logs_its_cause_in_the_waiting_request_s_record(self):
        """vocaro/queuekeeper#540: the journal says why each request was refused backfill, not only the placement text."""
        with self.backfill_setup(1000):
            for at in range(30, 35): lane_timing.record("ExampleProject", "suite", 900, at=at)
            cases = [("suite", {"project": "ExampleProject", "lane": "suite"}, "runsPastFree"),
                     ("unrecorded", {"project": "ExampleProject", "lane": "unrecorded"}, "tooLittleHistory"),
                     ("admit", None, "noTimingLane")]
            for name, lane, cause in cases:
                with self.subTest(cause), contextlib.redirect_stderr(StringIO()):
                    asked = resources.Admission(f"ExampleProject {name}", timeout=0, timing_lane=lane)
                    with self.assertRaises(TimeoutError), asked: self.fail("backfilled")
                    withdrawn, = [line for line in self.lines()
                                  if line["identity"] == asked.identity and line["event"] == "withdrawn"]
                    self.assertEqual(withdrawn["wait"]["backfillRefusals"], {cause: 1})

    def test_a_holder_whose_end_cannot_be_estimated_is_logged_as_the_cause_of_a_refused_backfill(self):
        with self.backfill_setup(1000, holder_history=False):
            for at in range(30, 35): lane_timing.record("ExampleProject", "check", 60, at=at)
            asked = resources.Admission("ExampleProject check", timeout=0,
                                        timing_lane={"project": "ExampleProject", "lane": "check"})
            with contextlib.redirect_stderr(StringIO()), self.assertRaises(TimeoutError), asked: self.fail("backfilled")
            withdrawn, = [line for line in self.lines() if line["identity"] == asked.identity and line["event"] == "withdrawn"]
            self.assertEqual(withdrawn["wait"]["backfillRefusals"], {"holderTooLittleHistory": 1})

    def test_only_the_final_reservation_blocker_counts_even_after_an_exclusive_holder(self):
        with contextlib.redirect_stderr(StringIO()), patch.dict(os.environ, {"HEAVY_QUIET_SECONDS": "0"}):
            request = resources.Admission("short", timeout=0)
            with resources.Admission("exclusive", exclusive=True, timeout=0), patch.dict(os.environ):
                os.environ.pop(resources.TOKEN)
                self.queue(self.waiter("gate", wholeHost=True, seen=time.time()))
                self.assertFalse(request._attempt())
                request._count()
                self.assertEqual(request.blockers, {"exclusiveHolding": 1})
                self.assertFalse(request.backfill_refusals)
            self.assertFalse(request._attempt())
            request._count()
            self.assertEqual(request.blockers, {"exclusiveHolding": 1, "wholeHostAhead": 1})
            self.assertEqual(request._seen()["wait"]["backfillRefusals"], {"noTimingLane": 1})

    def test_a_holder_without_a_timing_lane_and_one_past_its_estimate_have_distinct_causes(self):
        for at in range(30, 35): lane_timing.record("ExampleProject", "check", 60, at=at)
        timing = {"project": "ExampleProject", "lane": "check"}
        for lane, cause in [(None, "holderNoTimingLane"), (timing, "holderPastEstimate")]:
            with self.subTest(cause):
                owner = {"admitted": (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat(),
                         "timingLane": lane}
                request = resources.Admission("short", timeout=0, timing_lane=timing)
                self.assertIsNotNone(request._backfill_refusal({"owners": {"holder": owner}}, "gate"))
                self.assertEqual(request.backfill_cause, cause)

    def test_no_backfill_beside_a_holder_whose_end_cannot_be_estimated(self):
        with self.backfill_setup(1000, holder_history=False):
            for at in range(30, 35): lane_timing.record("ExampleProject", "check", 60, at=at)
            with contextlib.redirect_stderr(StringIO()), self.assertRaisesRegex(TimeoutError, re.escape(
                    "it may not backfill, since when ExampleProject build frees its slot cannot be estimated")):
                with resources.Admission("ExampleProject check", timeout=0,
                                         timing_lane={"project": "ExampleProject", "lane": "check"}): self.fail("backfilled")

    def test_backfill_that_outruns_its_usual_time_is_counted_as_an_overrun_in_the_report(self):
        """vocaro/queuekeeper#533: a backfilled run still holding its slot when its usual time is up may delay the gate
        beside it by as much; its ended line says by how much, and `qk admissions log` counts such overruns."""
        with self.backfill_setup(1000):
            for at in range(30, 35): lane_timing.record("ExampleProject", "quick", 0.001, at=at)
            with contextlib.redirect_stderr(StringIO()), resources.Admission(
                    "ExampleProject quick", timeout=0, timing_lane={"project": "ExampleProject", "lane": "quick"}) as quick:
                time.sleep(0.05)
            ended = [line for line in self.lines() if line["identity"] == quick.identity and line["event"] == "ended"][0]
            self.assertGreater(ended["backfill"]["overrunSeconds"], 0.04)
            printed = []
            resources.report(out=printed.append, wait_breakdown=True)
            (one_slot,) = [line for line in printed if line.startswith("one-slot:")]
            self.assertIn("; backfilled beside a waiting whole-host lane 1, 1 overran their usual time by 0s in all, max 0s",
                          one_slot)


class OrdinaryTests(QueuedRequests):
    def test_heavy_work_requested_behind_an_exclusive_request_waits_until_the_exclusive_job_has_run(self):
        # Heavy jobs kept taking freed slots while exclusive gates waited for them, for hours (#21).
        directory, log = resources.slot_directory(), Path(self.temp.name) / "admitted.log"
        directory.mkdir(parents=True)
        # Heavy work already running when the exclusive request asks.
        running = os.fdopen(resources.take_slot(directory, 1)[1])
        self.addCleanup(running.close)
        exclusive, line = self.request_exclusive("exclusive")
        self.assertIn(f"exclusive work needs every slot up to {mine('HEAVY_SLOTS_MAX=3')} free, and 1 is busy", line)
        # It ends as soon as it is admitted.
        exclusive.stdin.close()
        # A guaranteed slot is free, and the heavy request still waits.
        with contextlib.redirect_stderr(StringIO()) as error, self.assertRaisesRegex(TimeoutError, "behind exclusive work queued ahead of it: exclusive"):
            with resources.Admission("heavy", timeout=0): self.fail("admitted ahead of exclusive work")
        self.assertRegex(error.getvalue(), r"heavy: waiting \(\d+s\): "
                         + re.escape("it waits behind exclusive work queued ahead of it: exclusive\n"))
        # The running job finishes normally, then the exclusive job runs, and only then the heavy one.
        running.close()
        with contextlib.redirect_stderr(StringIO()), resources.Admission("heavy", timeout=stretched(30)) as heavy:
            self.assertEqual(log.read_text() if log.exists() else "", "exclusive\n")
            self.assertEqual([slot for slot, _fd in heavy.descriptors], [0])
        self.assertEqual(exclusive.wait(timeout=stretched(30)), 0)
        self.assertFalse((directory / "exclusive-queue.json").exists())

    def test_a_live_ordinary_waiter_is_not_overtaken_by_a_later_exclusive_waiter(self):
        directory = resources.slot_directory()
        directory.mkdir(parents=True)
        with patch.dict(os.environ, {"HEAVY_SLOTS": "1", "HEAVY_SLOTS_MAX": "1"}):
            with os.fdopen(resources.take_slot(directory, 1)[1]) as running:
                ordinary, line = self.request("ordinary-first")
                self.assertIn("waiting", line)
                exclusive, line = self.request_exclusive("exclusive-later")
                self.assertIn("ordinary work queued ahead of it: ordinary-first", line)
                ordinary.stdin.close()
                exclusive.stdin.close()
                running.close()
            self.assertEqual(self.admitted(2), ["ordinary-first", "exclusive-later"])
            self.assertEqual(ordinary.wait(timeout=stretched(30)), 0)
            self.assertEqual(exclusive.wait(timeout=stretched(30)), 0)
        self.assertFalse((directory / resources.QUEUE).exists())

    def test_child_requests_keep_inherited_admission_without_reusing_transport_age(self):
        old = time.time() - 60
        with patch.dict(os.environ, {resources.REQUEST_STARTED: str(old)}), \
                resources.request_order(old), contextlib.redirect_stderr(StringIO()):
            with resources.Admission("dispatched", timeout=0) as admitted:
                self.assertEqual(admitted.ordered, old)
                with resources.child_requests():
                    self.assertNotIn(resources.REQUEST_STARTED, os.environ)
                    self.assertGreater(resources.request_started(), old + 30)
                    self.assertTrue(resources.inherited())
                self.assertEqual(resources.request_started(), old)
                self.assertEqual(os.environ[resources.REQUEST_STARTED], str(old))

    def test_an_older_ordinary_request_runs_before_later_exclusive_arrivals(self):
        # All slots are held when ordinary work arrives. Later exclusive work must wait for it,
        # as ordinary work already waits for an older exclusive request in the opposite control.
        directory = resources.slot_directory()
        directory.mkdir(parents=True)
        with patch.dict(os.environ, {"HEAVY_SLOTS_MAX": "2"}), contextlib.redirect_stderr(StringIO()):
            with os.fdopen(resources.take_slot(directory, 1)[1]) as first, \
                    os.fdopen(resources.take_slot(directory, 2, start=1)[1]):
                ordinary, later = resources.Place(), [resources.Place() for _ in range(3)]
                with self.assertRaises(TimeoutError):
                    with resources.Admission("ordinary", timeout=0, place=ordinary): self.fail("admitted")
                for index, place in enumerate(later):
                    with self.assertRaisesRegex(TimeoutError, "ordinary work queued ahead of it: ordinary"):
                        with resources.Admission(f"later bench {index}", exclusive=True, timeout=0, place=place): self.fail("admitted")
                first.close()
                with resources.Admission("ordinary", timeout=0, place=ordinary) as admitted:
                    self.assertEqual([slot for slot, _ in admitted.descriptors], [0])
                ordinary.leave()
                for place in later: place.leave()
            # Cancellation/total-timeout cleanup leaves no ghost request to hold the next one.
            self.assertFalse((directory / resources.QUEUE).exists())
            with resources.Admission("next", exclusive=True, timeout=0): pass

    def test_repeated_remote_declines_keep_the_original_age_when_the_request_rejoins(self):
        # A remote decline's process ends and its queue record disappears. Recreated admissions
        # must sort by the original elapsed request age, rather than the latest retry's process.
        from queuekeeper import offload_host
        directory = resources.slot_directory()
        directory.mkdir(parents=True)
        older, later = time.time() - 60, time.time() - 30
        with os.fdopen(resources.take_slot(directory, 1)[1]) as held, \
                patch.dict(os.environ, {"HEAVY_SLOTS": "1", "HEAVY_SLOTS_MAX": "1"}), \
                contextlib.redirect_stderr(StringIO()):
            with resources.request_order(later): place = resources.Place()
            with self.assertRaises(TimeoutError):
                with resources.Admission("later bench", exclusive=True, place=place, timeout=0): pass
            for _ in range(3):
                with resources.request_order(older), self.assertRaises(TimeoutError):
                    with resources.Admission("older remote", timeout=0): self.fail("admitted")
                # Without a retained place, a declined dispatch leaves its record and checkout.
                queued = json.loads((directory / resources.QUEUE).read_text())["waiters"]
                self.assertEqual([waiter["label"] for waiter in queued], ["later bench"])
                # A capacity preflight must not let a later exclusive waiter hide capacity from this request.
                self.assertIsNone(offload_host.queued_ahead(directory, 1, 1, [], before=older))
                self.assertEqual(offload_host.queued_ahead(directory, 1, 1, [])[0], "exclusive")
            held.close()
            with resources.request_order(older), resources.Admission("older remote", timeout=0): pass
            with resources.Admission("later bench", exclusive=True, place=place, timeout=0): pass
            place.leave()
            self.assertFalse((directory / resources.QUEUE).exists())

    def test_ordinary_places_are_removed_on_stop_and_do_not_block_other_ordinary_work(self):
        directory = resources.slot_directory()
        directory.mkdir(parents=True)
        place = resources.Place()
        with os.fdopen(resources.take_slot(directory, 1)[1]) as held, \
                patch.dict(os.environ, {"HEAVY_SLOTS": "1", "HEAVY_SLOTS_MAX": "1"}), \
                contextlib.redirect_stderr(StringIO()):
            with self.assertRaises(TimeoutError):
                with resources.Admission("older", timeout=0, place=place): pass
            held.close()
            with resources.Admission("another ordinary", timeout=0): pass
            self.addCleanup(processes._stops.clear)
            processes.request_stop(signal.SIGTERM)
            with os.fdopen(resources.take_slot(directory, 1)[1]), self.assertRaises(processes.Interrupted):
                with resources.Admission("older", timeout=0, place=place): pass
            processes._stops.clear()
            self.assertFalse((directory / resources.QUEUE).exists())

    def test_away_places_keep_their_age_without_holding_back_a_free_host(self):
        from queuekeeper import offload_host
        for ordinary in [False, True]:
            with self.subTest(ordinary=ordinary), contextlib.redirect_stderr(StringIO()):
                waiter = self.waiter("away", queuedAt=time.time() - 600,
                                     seen=time.time() - resources.PLACE_SECONDS - 1, ordinary=ordinary)
                queue = self.queue(waiter)
                with resources.Admission("later bench", exclusive=True, timeout=0): pass
                self.assertEqual(json.loads(queue.read_text())["waiters"], [waiter])
                self.assertIsNone(offload_host.queued_ahead(resources.slot_directory(), 2, 3, []))
                for malformed in [None, True, "not a timestamp"]:
                    self.queue({**waiter, "seen": malformed})
                    with resources.Admission("later bench", exclusive=True, timeout=0): pass
                    self.assertIsNone(offload_host.queued_ahead(resources.slot_directory(), 2, 3, []))
                queue.unlink()

    def test_nested_work_does_not_wait_behind_an_exclusive_request_that_waits_for_it(self):
        with contextlib.redirect_stderr(StringIO()), resources.Admission("running", timeout=0):
            exclusive, line = self.request_exclusive("exclusive")
            self.assertIn(f"exclusive work needs every slot up to {mine('HEAVY_SLOTS_MAX=3')} free, and 1 is busy", line)
            # Waiting would deadlock until the timeout: the exclusive request waits for this job.
            with resources.Admission("nested", timeout=0) as nested:
                self.assertTrue(nested.reused)
            exclusive.stdin.close()
        self.assertEqual(self.admitted(1), ["exclusive"])
        self.assertEqual(exclusive.wait(timeout=stretched(30)), 0)


class ModelTests(QueuedRequests):
    def test_model_runs_exclude_each_other_while_heavy_work_runs_beside_them(self):
        # One model workload per machine is a limit of the hardware: two processes driving one Mac's
        # on-device model both stalled. Builds and tests need not wait for it (#28).
        model = resources.slot_directory() / "model"
        first, line = self.request("first", model=True)
        self.assertIn("heavy: slot 0 and the model after", line)
        with contextlib.redirect_stderr(StringIO()) as error, self.assertRaisesRegex(TimeoutError, "the on-device model, one run at a time, is held by first"):
            with resources.Admission("second", model=True, timeout=0): self.fail("admitted beside a model run")
        self.assertRegex(error.getvalue(), r"heavy: waiting \(\d+s\): "
                         + re.escape("the on-device model, one run at a time, is held by first\n"))
        with contextlib.redirect_stderr(StringIO()), resources.Admission("heavy", timeout=0) as heavy:
            self.assertEqual([slot for slot, _fd in heavy.descriptors], [1])
        first.stdin.close()
        self.assertEqual(first.wait(timeout=stretched(30)), 0)
        with contextlib.redirect_stderr(StringIO()), resources.Admission("second", model=True, timeout=0) as second:
            self.assertEqual([slot for slot, _fd in second.descriptors], [0])
            self.assertIn(second.identity, model.read_text())
        # Both or neither: a model request that finds no slot leaves the model free.
        self.hold(0, 1, 2)
        with contextlib.redirect_stderr(StringIO()), self.assertRaisesRegex(TimeoutError, "slots are busy"):
            with resources.Admission("unslotted", model=True, timeout=0): self.fail("admitted without a slot")
        with model.open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_exclusive_work_waits_for_a_model_run_and_holds_the_model_itself(self):
        generate, _line = self.request("generate", model=True)
        self.assertEqual(self.admitted(1), ["generate"])
        exclusive, line = self.request_exclusive("exclusive")
        self.assertIn("the on-device model, one run at a time, is held by generate", line)
        generate.stdin.close()
        self.assertEqual(self.admitted(2), ["generate", "exclusive"])
        # Exclusive admission holds the host, the model with it.
        with contextlib.redirect_stderr(StringIO()), self.assertRaisesRegex(TimeoutError, "it waits behind exclusive work holding the host: exclusive"):
            with resources.Admission("beside", model=True, timeout=0): self.fail("admitted beside exclusive work")
        exclusive.stdin.close()
        self.assertEqual((generate.wait(timeout=stretched(30)), exclusive.wait(timeout=stretched(30))), (0, 0))

    def test_a_model_run_inside_heavy_admission_is_refused_and_inside_model_or_exclusive_admission_reuses_it(self):
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        advice = 'Request it in the outer admission with `qk admit --model` or set "model": true on the outer lane'
        with contextlib.redirect_stderr(StringIO()), resources.Admission("heavy", timeout=0):
            with self.assertRaisesRegex(RuntimeError, re.escape(advice)):
                with resources.Admission("generate", model=True, timeout=0): self.fail("admitted without the model")
            # Nor can a heavy owner claim the model in its token.
            token = json.loads(os.environ[resources.TOKEN])
            token["model"] = True
            os.environ[resources.TOKEN] = json.dumps(token)
            with self.assertRaisesRegex(RuntimeError, "capability"):
                resources.inherited(model=True)
        for options in [{"model": True}, {"exclusive": True}]:
            with self.subTest(**options), contextlib.redirect_stderr(StringIO()), \
                    resources.Admission("outer", timeout=0, **options) as outer:
                token = json.loads(os.environ[resources.TOKEN])
                self.assertTrue(token["model"])
                self.assertTrue(json.loads(guard.read_text())["owners"][outer.identity]["model"])
                self.assertIn(str(resources.slot_directory() / "model"), [item["path"] for item in token["locks"]])
                for nested in [{"model": True}, {}]:
                    with resources.Admission("nested", timeout=0, **nested) as inner:
                        self.assertTrue(inner.reused)
                if options.get("model"):
                    with self.assertRaisesRegex(RuntimeError, "exclusive"):
                        with resources.Admission("exclusive", exclusive=True, timeout=0): pass
        self.assertFalse(guard.exists())

    def test_a_model_run_requested_behind_an_exclusive_request_waits_until_the_exclusive_job_has_run(self):
        directory, log = resources.slot_directory(), Path(self.temp.name) / "admitted.log"
        directory.mkdir(parents=True)
        running = os.fdopen(resources.take_slot(directory, 1)[1])
        self.addCleanup(running.close)
        exclusive, line = self.request_exclusive("exclusive")
        self.assertIn(f"exclusive work needs every slot up to {mine('HEAVY_SLOTS_MAX=3')} free, and 1 is busy", line)
        exclusive.stdin.close()
        # A guaranteed slot and the model are free, and the model run still waits.
        with contextlib.redirect_stderr(StringIO()) as error, self.assertRaisesRegex(TimeoutError, "behind exclusive work queued ahead of it: exclusive"):
            with resources.Admission("generate", model=True, timeout=0): self.fail("admitted ahead of exclusive work")
        self.assertRegex(error.getvalue(), r"heavy: waiting \(\d+s\): "
                         + re.escape("it waits behind exclusive work queued ahead of it: exclusive\n"))
        running.close()
        with contextlib.redirect_stderr(StringIO()), resources.Admission("generate", model=True, timeout=stretched(30)) as generate:
            self.assertEqual(log.read_text() if log.exists() else "", "exclusive\n")
            self.assertEqual([slot for slot, _fd in generate.descriptors], [0])
        self.assertEqual(exclusive.wait(timeout=stretched(30)), 0)

    def test_a_model_lane_and_a_group_that_runs_it_hold_the_model(self):
        root = Path(self.temp.name)
        probe = [sys.executable, "-c", f"import json, os; print('model', json.loads(os.environ[{resources.TOKEN!r}]).get('model'))"]
        (root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "Model", "lanes": {
            "generate": {"command": probe, "resource": "heavy", "model": True},
            "build": {"command": probe, "resource": "heavy"},
            "both": {"parallel": ["generate", "build"], "resource": "heavy", "model": True}}}))
        with patch.object(cli, "refresh_policy", return_value="policy"), patch.object(cli, "source_identity", return_value={}), \
                contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()):
            for lane in ["generate", "build", "both"]:
                self.assertEqual(cli.main(["--project", str(root), "run", lane]), 0, lane)
        logs = root / ".build/queuekeeper"
        for log, held in [("generate/run.log", True), ("build/run.log", False), ("both/lanes/generate.log", True),
                          ("both/lanes/build.log", True)]:
            self.assertIn(f"model {held}", (logs / log).read_text(), log)
