"""The log of admission attempts, holds and waits and the summaries drawn from it."""
import contextlib
from datetime import datetime
import fcntl
from io import StringIO
import json
import os
import pwd
import re
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from unittest.mock import patch

import host_isolation
from host_isolation import stretched
from queuekeeper import cli, offload_host, processes, resources
from test_support.admission import AdmissionCase, mine


class SlowAttempts:
    """Admission's clock, as resources reads it, with each attempt to admit taking two seconds more by it, as an
    attempt may on a loaded host, so that a test cannot pass only because its host was fast (#15)."""
    skew = 0.0

    class Clock:
        def __getattr__(self, name): return getattr(time, name)
        def monotonic(self): return time.monotonic() + SlowAttempts.skew
    clock = Clock()

    def attempt(admission, _attempt=resources.Admission._attempt):
        try: return _attempt(admission)
        finally: SlowAttempts.skew += 2


class AdmissionLogTests(AdmissionCase):
    """The host's admission log, from which an audit counts admissions, waits and holds (#51)."""
    def test_the_default_log_is_in_the_accounts_durable_state_whatever_home_a_session_sets(self):
        os.environ.pop("HEAVY_SLOT_DIR")
        state = "Library/Application Support" if sys.platform == "darwin" else ".local/state"
        expected = Path(pwd.getpwuid(os.getuid()).pw_dir) / state / "queuekeeper/admissions.jsonl"
        with patch.dict(os.environ, {"HOME": self.temp.name}):
            self.assertEqual(resources.log_path(), expected)

    def test_an_admission_writes_a_line_and_its_end_another_with_the_seconds_held(self):
        for kind, options, slots in [("heavy", {}, [0]), ("model", {"model": True}, [0]),
                                     ("exclusive", {"exclusive": True}, [0, 1, 2])]:
            with self.subTest(kind), contextlib.redirect_stderr(StringIO()):
                resources.log_path().unlink(missing_ok=True)
                with resources.Admission(kind, timeout=0, **options) as admission:
                    self.assertEqual([line["event"] for line in self.lines()], ["admitted"])
                    # Nested work reuses the admission and writes nothing.
                    with resources.Admission("nested", timeout=0) as nested:
                        self.assertTrue(nested.reused)
                    self.assertEqual(len(self.lines()), 1)
                    time.sleep(0.05)
                admitted, ended = self.lines()
                for line, event in [(admitted, "admitted"), (ended, "ended")]:
                    self.assertEqual((line["event"], line["identity"], line["pid"], line["kind"], line["label"], line["slots"]),
                                     (event, admission.identity, os.getpid(), kind, kind, slots))
                    self.assertIsNotNone(datetime.fromisoformat(line["time"]).tzinfo)
                self.assertGreaterEqual(admitted["waited"], 0)
                # At least the time it slept; a busy host only lengthens it.
                self.assertGreaterEqual(ended["held"], 0.05)
                self.assertEqual(ended["outcome"], "released")

    def test_each_end_is_logged_with_the_outcome_that_settled_its_guard_entry(self):
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        cases = [("released", None), ("not-started", processes.NotStarted("Command did not start")),
                 ("stopped", processes.Interrupted(signal.SIGTERM, "after its command")),
                 ("timed-out", processes.TimedOut("Command timed out")), ("uncertain", RuntimeError("children may remain"))]
        for outcome, failure in cases:
            with self.subTest(outcome):
                guard.unlink(missing_ok=True)
                with contextlib.redirect_stderr(StringIO()), contextlib.ExitStack() as stack:
                    if failure is not None: stack.enter_context(self.assertRaises(type(failure)))
                    with resources.Admission(outcome, timeout=0) as admission:
                        if failure is not None: raise failure
                ended = self.lines()[-1]
                self.assertEqual((ended["event"], ended["identity"], ended["outcome"]), ("ended", admission.identity, outcome))
                # Only an uncertain end keeps its entry, marked for inspection.
                owners = json.loads(guard.read_text())["owners"] if guard.exists() else {}
                self.assertEqual(owners.get(admission.identity, {}).get("uncertain"), True if outcome == "uncertain" else None)

    def test_a_request_that_stops_waiting_writes_one_line_and_its_refused_attempts_none(self):
        self.hold(0, 1, 2)
        queue = resources.slot_directory() / "exclusive-queue.json"
        real, refused = resources.Admission._attempt, []
        def attempt(admission):
            if admission.label == "failed": raise RuntimeError("Cannot establish the admission owner's process identity")
            admitted = real(admission)
            refused.append(len(self.lines()))
            if admission.label == "stopped" and len(refused) == 3: processes.request_stop(signal.SIGTERM)
            return admitted
        self.addCleanup(processes._stops.clear)
        cases = [("timed-out", "timed-out", TimeoutError, {}, 0), ("stopped", "stopped", processes.Interrupted, {}, 60),
                 ("failed", "failed", RuntimeError, {}, 60), ("exclusive", "timed-out", TimeoutError, {"exclusive": True}, 0)]
        for label, outcome, failure, options, timeout in cases:
            with self.subTest(label), patch.object(resources.Admission, "_attempt", attempt), \
                    contextlib.redirect_stderr(StringIO()):
                resources.log_path().unlink(missing_ok=True)
                refused.clear()
                admission = resources.Admission(label, timeout=timeout, **options)
                with self.assertRaises(failure):
                    with admission: self.fail("admitted")
                processes._stops.clear()
                # Each refusal left the log empty.
                self.assertEqual(refused, [0] * (3 if label == "stopped" else 0 if label == "failed" else 1))
                (line,) = self.lines()
                self.assertEqual((line["event"], line["identity"], line["kind"], line["label"], line["outcome"]),
                                 ("withdrawn", admission.identity, admission.kind, label, outcome))
                self.assertGreaterEqual(line["waited"], 0)
                self.assertFalse(queue.exists())

    def test_a_log_that_cannot_be_written_never_fails_or_holds_up_admission(self):
        log, guard = resources.log_path(), Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        log.parent.mkdir(parents=True)
        # A FIFO no process reads, which a plain open would wait on for a reader. In a process of its
        # own, so that a wait fails the test instead of hanging the suite.
        os.mkfifo(log)
        script = "from queuekeeper import resources\nwith resources.Admission('fifo', timeout=0): print('admitted')\n"
        environment = {**os.environ, "PYTHONPATH": host_isolation.pythonpath()}
        result = subprocess.run([sys.executable, "-c", script], env=environment, capture_output=True, text=True,
                                timeout=stretched(120))
        self.assertEqual((result.returncode, result.stdout), (0, "admitted\n"), result.stderr)
        self.assertEqual(result.stderr.count("heavy: the admission log was not written: "), 2, result.stderr)
        self.assertFalse(guard.exists())
        # A directory, which cannot be opened for writing.
        log.unlink()
        log.mkdir()
        with contextlib.redirect_stderr(StringIO()) as error:
            with resources.Admission("unwritten", timeout=0) as admission:
                self.assertIn(admission.identity, json.loads(guard.read_text())["owners"])
            self.assertFalse(guard.exists())
            # A request that stops waiting fails as it would have: `qk run --if-free` tells a busy host by it.
            self.hold(0, 1, 2)
            with self.assertRaisesRegex(TimeoutError, "Resource queue busy"):
                with resources.Admission("refused", timeout=0): self.fail("admitted")
        self.assertEqual(error.getvalue().count("heavy: the admission log was not written: "), 3, error.getvalue())
        # Nor does a coordination lock that cannot be opened to log the withdrawal.
        with patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(Path(self.temp.name) / "gone")}), \
                patch.object(resources.Admission, "_attempt", side_effect=TimeoutError("Resource queue busy")):
            with self.assertRaisesRegex(TimeoutError, "Resource queue busy"):
                with resources.Admission("refused", timeout=0): self.fail("admitted")

    def test_the_log_stays_within_its_bound_and_keeps_the_newest_lines(self):
        log, limit, identities = resources.log_path(), 2000, []
        with patch.object(resources, "LOG_LIMIT", limit), patch.object(offload_host, "LOG_GENERATIONS", 3), \
                contextlib.redirect_stderr(StringIO()):
            for number in range(20):
                with resources.Admission(f"job {number}", timeout=0) as admission:
                    identities.append(admission.identity)
            names = offload_host.admission_logs()
            self.assertEqual(sorted(path.name for path in log.parent.glob("admissions*.jsonl")), sorted(names))
            sizes = [log.with_name(name).stat().st_size for name in names]
            self.assertTrue(all(size <= limit for size in sizes), sizes)
            counts = []
            for whole in (False, True):
                entries, unreadable = resources.read_log(whole=whole)
                self.assertEqual(unreadable, 0)
                kept = [entry["identity"] for entry in entries if entry["event"] == "admitted"]
                # The admissions written outgrew every generation, so the oldest were dropped.
                self.assertLess(len(kept), len(identities))
                # The newest, oldest first, with none missing between the generations.
                self.assertEqual(kept, identities[-len(kept):])
                counts.append(len(kept))
        # A report reads the generations before the previous one too.
        self.assertLess(*counts)
        self.assertEqual((entries[-1]["event"], entries[-1]["identity"]), ("ended", identities[-1]))

    def test_concurrent_admissions_are_logged_in_the_order_they_held_their_slots(self):
        # Two slots and no adaptive ones, so that six requests in processes of their own contend for them.
        labels = ["a", "b", "c", "d", "e", "f"]
        requests = [self.request(label, variables={"HEAVY_SLOTS_MAX": "2"}) for label in labels]
        for label, (_request, line) in zip(labels, requests):
            self.assertRegex(line, r"heavy: slot " if label in "ab" else r"heavy: waiting \(\d+s\): all 2 guaranteed slots are busy")
        for request, _line in requests: request.stdin.close()
        self.assertEqual([request.wait(timeout=stretched(120)) for request, _line in requests], [0] * len(labels))
        entries = self.lines()
        self.assertEqual(sorted((entry["label"], entry["event"]) for entry in entries),
                         sorted((label, event) for label in labels for event in ["admitted", "ended"]))
        # Replayed in order, the log holds no more admissions at once than there are slots: an end is
        # written before its slot can be taken again, and an admission while it holds its slots.
        holding, most = set(), 0
        for entry in entries:
            if entry["event"] == "admitted": holding.add(entry["identity"])
            else: holding.remove(entry["identity"])
            most = max(most, len(holding))
        self.assertEqual(most, 2)
        waited = {entry["label"]: entry["waited"] for entry in entries if entry["event"] == "admitted"}
        self.assertTrue(all(waited[label] > 0 for label in "cdef"), waited)

    def test_the_summary_counts_the_requests_of_a_period_per_kind_and_label(self):
        def line(identity, event, kind, label, time, **fields):
            return json.dumps({"time": time, "event": event, "identity": identity, "pid": 1, "kind": kind,
                               "label": label, **fields}) + "\n"
        log = resources.log_path()
        log.parent.mkdir(parents=True)
        previous = [
            # Admitted before the log's first line: only its end is left, and it counts in no period.
            line("old", "ended", "exclusive", "gate", "2026-10-19T22:00:00+00:00", outcome="released", held=100),
            # Admitted before the period.
            line("x1", "admitted", "exclusive", "gate", "2026-10-19T23:00:00+00:00", waited=50),
            line("x1", "ended", "exclusive", "gate", "2026-10-20T01:00:00+00:00", outcome="released", held=7200)]
        current = [
            line("x2", "admitted", "exclusive", "gate", "2026-10-20T08:00:00+00:00", waited=600),
            line("h1", "admitted", "heavy", "test", "2026-10-20T09:00:00+00:00", waited=5),
            line("x2", "ended", "exclusive", "gate", "2026-10-20T08:30:00+00:00", outcome="released", held=1800),
            line("x3", "admitted", "exclusive", "gate", "2026-10-20T10:00:00+00:00", waited=3000),
            line("x3", "ended", "exclusive", "gate", "2026-10-20T10:01:00+00:00", outcome="uncertain", held=60),
            line("h1", "ended", "heavy", "test", "2026-10-20T09:05:00+00:00", outcome="released", held=300),
            # Admitted with no end logged: still held, or killed.
            line("x4", "admitted", "exclusive", "bench", "2026-10-20T12:00:00+00:00", waited=0),
            line("w1", "withdrawn", "exclusive", "gate", "2026-10-20T13:00:00+00:00", outcome="timed-out", waited=5400),
            line("m1", "admitted", "model", "generate", "2026-10-20T14:00:00+00:00", waited=30),
            "a torn line\n",
            line("m1", "ended", "model", "generate", "2026-10-20T14:01:30+00:00", outcome="stopped", held=90),
            # Admitted after the period.
            line("h2", "admitted", "heavy", "test", "2026-10-21T01:00:00+00:00", waited=1)]
        log.with_name(resources.PREVIOUS_LOG).write_text("".join(previous))
        log.write_text("".join(current))
        expected = [
            "Requests made from 2026-10-20 00:00 UTC until 2026-10-21 00:00 UTC:",
            "exclusive: 3 admitted, 1 withdrawn (timed-out 1); waited mean 37m30s, max 1h30m; held mean 15m30s, "
            "max 30m00s, total 31m00s; ends released 1, uncertain 1, unlogged 1",
            "  gate: 2 admitted, 1 withdrawn (timed-out 1); waited mean 50m00s, max 1h30m; held mean 15m30s, "
            "max 30m00s, total 31m00s; ends released 1, uncertain 1",
            "  bench: 1 admitted; waited mean 0s, max 0s; ends unlogged 1",
            "model: 1 admitted; waited mean 30s, max 30s; held mean 1m30s, max 1m30s, total 1m30s; ends stopped 1",
            "  generate: 1 admitted; waited mean 30s, max 30s; held mean 1m30s, max 1m30s, total 1m30s; ends stopped 1",
            "heavy: 1 admitted; waited mean 5s, max 5s; held mean 5m00s, max 5m00s, total 5m00s; ends released 1",
            "  test: 1 admitted; waited mean 5s, max 5s; held mean 5m00s, max 5m00s, total 5m00s; ends released 1",
            "1 line(s) could not be read."]
        copies = Path(self.temp.name) / "copies"
        copies.mkdir()
        for name in [resources.PREVIOUS_LOG, resources.LOG]: shutil.copy(log.with_name(name), copies / name)
        period = ["--since", "2026-10-20T00:00:00+00:00", "--until", "2026-10-21T00:00+00:00"]
        with patch.dict(os.environ, {"TZ": "UTC"}):
            time.tzset()
            self.addCleanup(time.tzset)
            for source in [[], [str(copies / resources.PREVIOUS_LOG), str(copies / resources.LOG)]]:
                with self.subTest(source=source), contextlib.redirect_stdout(StringIO()) as output:
                    self.assertEqual(cli.main(["--project", self.temp.name, "admissions", "log", *period, *source]), 0)
                printed = output.getvalue().splitlines()
                self.assertEqual(printed[0], f"Admission log {', '.join(source) or log}, from 2026-10-19 22:00 UTC "
                                             "to 2026-10-21 01:00 UTC.")
                self.assertEqual(printed[1:], expected)
            # A period that begins before the log says what it no longer holds.
            with contextlib.redirect_stdout(StringIO()) as output:
                self.assertEqual(cli.main(["--project", self.temp.name, "admissions", "log", "--since", "2026-10-01T00:00+00:00"]), 0)
            self.assertIn("The period begins before the log does: requests made before 2026-10-19 22:00 UTC are no "
                          "longer in it.", output.getvalue())

    def test_each_kind_of_refusal_is_logged_with_what_the_request_saw_and_its_message_names_the_limit(self):
        # The log recorded no refusal, so an audit rebuilt why requests waited from the holders logged, and a
        # waiting message named a threshold but not which limit it was, or no value at all (#49).
        os.environ["HEAVY_BUSY_LIMIT"] = "40"
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        queue, born = resources.slot_directory() / "exclusive-queue.json", resources.process_start(os.getpid())

        def hold(*slots):
            """Slots held as a caller of the old slot API holds them, outside the guard, for one case."""
            def setup(stack):
                directory = resources.slot_directory()
                directory.mkdir(parents=True, exist_ok=True)
                for slot in slots:
                    _slot, fd = resources.take_slot(directory, slot + 1, start=slot)
                    os.write(fd, b"other holder\n")
                    stack.callback(os.close, fd)
            return setup

        def holding(label, **options):
            """An admission held here, which a request from this process then makes without inheriting it. It
            ends released whatever the case does, so that a failed case leaves no uncertain entry for the next."""
            def setup(stack):
                admission = resources.Admission(label, timeout=0, **options).__enter__()
                stack.callback(admission.__exit__, None, None, None)
                stack.enter_context(patch.dict(os.environ))
                os.environ.pop(resources.TOKEN)
            return setup

        def write(path, value):
            def setup(stack):
                path.parent.mkdir(parents=True, exist_ok=True)
                contents = value() if callable(value) else value
                path.write_text(contents if isinstance(contents, str) else json.dumps(contents))
                stack.callback(path.unlink, missing_ok=True)
            return setup

        listed = "; `python3 scripts/qk admissions recover` lists it"
        recover = " and requires inspection" + listed
        busy = "all 2 guaranteed slots are busy and "
        # Each kind, what refuses the request with it, and the waiting message it prints, word for word: the limit that
        # refused it and the limit's value, beside what the attempt read. A busy share or level of None cannot be read.
        cases = [
            ("cpu", [hold(0, 1)], {}, 90.0, 1, {}, 0, busy + f"the CPU is 90% busy, at or above {mine('HEAVY_BUSY_LIMIT=40%')}"),
            ("cpu", [hold(0, 1)], {}, None, 1, {}, 0,
             busy + f"the CPU's busy share, which {mine('HEAVY_BUSY_LIMIT=40%')} bounds, is unavailable"),
            ("memory", [hold(0, 1)], {}, 10.0, 2, {}, 0, busy + "memory pressure is level 2 (warning), not 1 (normal)"),
            ("memory", [hold(0, 1)], {}, 10.0, 4, {}, 0, busy + "memory pressure is level 4 (critical), not 1 (normal)"),
            ("memory", [hold(0, 1)], {}, 10.0, None, {}, 0, busy + "memory pressure, which must be level 1 (normal), cannot be read"),
            ("settle", [hold(0, 1)], {}, 10.0, 1, {"HEAVY_SETTLE_SECONDS": "3600"}, 0,
             busy + "the CPU does not yet show the job admitted {seconds}s ago, within HEAVY_SETTLE_SECONDS=3600"),
            ("slots", [hold(0, 1, 2)], {}, 10.0, 1, {}, 0, busy + f"so is every slot up to {mine('HEAVY_SLOTS_MAX=3')}"),
            ("slots", [hold(0, 1)], {}, 10.0, 1, {"HEAVY_SLOTS_MAX": "2"}, 0,
             busy + f"{mine('HEAVY_SLOTS_MAX=2')} allows none beyond them"),
            ("slots", [hold(0)], {"exclusive": True}, 10.0, 1, {}, 0,
             f"exclusive work needs every slot up to {mine('HEAVY_SLOTS_MAX=3')} free, and 1 is busy"),
            ("slots", [hold(0, 2)], {"exclusive": True}, 10.0, 1, {}, 0,
             f"exclusive work needs every slot up to {mine('HEAVY_SLOTS_MAX=3')} free, and 2 are busy"),
            ("slots", [hold(0)], {"whole_host": True}, 10.0, 1, {}, 0,
             "a whole-host lane needs every guaranteed slot (HEAVY_SLOTS=2) free, and 1 is busy"),
            ("slots", [hold(0)], {"whole_host": True}, 40.0, 1, {}, 0,
             "a whole-host lane needs every guaranteed slot (HEAVY_SLOTS=2) free, and 1 is busy"),
            ("slots", [hold(0)], {"whole_host": True}, None, 1, {}, 0,
             "a whole-host lane needs every guaranteed slot (HEAVY_SLOTS=2) free, and 1 is busy"),
            ("slots", [holding("whole", whole_host=True)], {"whole_host": True}, 10.0, 1, {}, 1,
             "a whole-host lane needs every guaranteed slot (HEAVY_SLOTS=2) free, and 2 are busy"),
            ("slots", [write(queue, lambda: {"vocaroEngineering": 1, "waiters": [{"identity": "ahead", "pid": os.getpid(),
             "start": born, "label": "tests", "ordinary": True, "seen": time.time()}]})], {"whole_host": True}, 10.0, 1, {}, 0,
             "it waits behind ordinary work queued ahead of it: tests"),
            ("wholeHost", [write(queue, lambda: {"vocaroEngineering": 1, "waiters": [{"identity": "ahead",
             "pid": os.getpid(), "start": born, "label": "whole", "wholeHost": True, "seen": time.time()}]})],
             {"whole_host": True}, 10.0, 1, {}, 0, "it waits behind a whole-host lane queued ahead of it: whole"),
            # A stranded entry recovery leaves is counted as the slot it held, here the lowest, since no slot file names
            # it, so that only work beyond the free slots waits (#89).
            ("stranded", [write(guard, {"vocaroEngineering": 1, "owners": {"stuck": {"pid": os.getpid(), "start": born,
             "label": "stuck", "exclusive": False, "uncertain": True}}}), hold(1, 2)], {}, 10.0, 1, {}, 1,
             busy + f"so is every slot up to {mine('HEAVY_SLOTS_MAX=3')}; the guard entry of stuck, PID {os.getpid()}, is uncertain "
             "and requires inspection (its owner still runs), and is counted as slot 0" + listed),
            # One whose owner's PID another process now has, main's dead case, is no longer counted: admission frees it
            # at once (vocaro/queuekeeper#23; test_a_dead_entry_is_freed_at_once_and_counted_in_no_refusal). An uncertain
            # one whose owner still runs is.
            ("stranded", [write(guard, {"vocaroEngineering": 1, "owners": {"stuck": {"pid": os.getpid(), "start": born,
             "label": "stuck", "exclusive": False, "uncertain": True}}})], {"exclusive": True}, 10.0, 1, {}, 1,
             f"exclusive work needs every slot up to {mine('HEAVY_SLOTS_MAX=3')} free, and 1 is busy; the guard entry of stuck, PID "
             f"{os.getpid()}, is uncertain and requires inspection (its owner still runs), and is counted as slot 0" + listed),
            ("guard", [write(guard, {"vocaroEngineering": 2, "owners": {}})], {}, 10.0, 1, {}, None,
             f"the guard {guard} is unreadable or not in admission's format" + recover),
            ("guard", [write(guard, "{")], {}, 10.0, 1, {}, None,
             f"the guard {guard} is unreadable or not in admission's format" + recover),
            ("exclusive", [write(queue, {"vocaroEngineering": 1, "waiters": [{"identity": "ahead", "pid": os.getpid(),
             "start": born, "label": "bench"}]})], {}, 10.0, 1, {}, 0, "it waits behind exclusive work queued ahead of it: bench"),
            # Exclusive work that holds the host refuses by its slots and the model, and the message names that work.
            ("exclusive", [holding("bench", exclusive=True)], {}, 10.0, 1, {}, 1,
             "it waits behind exclusive work holding the host: bench"),
            ("exclusive", [holding("bench", exclusive=True)], {"model": True}, 10.0, 1, {}, 1,
             "it waits behind exclusive work holding the host: bench"),
            # Another model run is not exclusive work.
            ("model", [holding("generate", model=True)], {"model": True}, 10.0, 1, {}, 1,
             "the on-device model, one run at a time, is held by generate")]
        for kind, setups, options, busy_read, level, variables, holders, message in cases:
            with self.subTest(message), contextlib.ExitStack() as stack:
                stack.enter_context(patch.dict(os.environ, {"HEAVY_SETTLE_SECONDS": "0", **variables}))
                # The load is logged beside the busy share, though it no longer refuses.
                stack.enter_context(patch.object(resources.os, "getloadavg", return_value=(3.0, 3.0, 3.0)))
                stack.enter_context(patch.object(resources, "cpu_busy",
                                                 return_value=(None, None) if busy_read is None else (busy_read, 15.0)))
                stack.enter_context(patch.object(resources, "memory_level", return_value=level))
                # On a loaded Mac one attempt took over a second, and the wait was logged as 1s, not 0s (#15). Each
                # attempt here takes two seconds by admission's clock, so the wait logged is never 0s and is not pinned.
                stack.enter_context(patch.object(resources, "time", SlowAttempts.clock))
                stack.enter_context(patch.object(resources.Admission, "_attempt", SlowAttempts.attempt))
                error = stack.enter_context(contextlib.redirect_stderr(StringIO()))
                for setup in setups: setup(stack)
                resources.log_path().unlink(missing_ok=True)
                admission = resources.Admission("asked", timeout=0, **options)
                with self.assertRaises(TimeoutError) as raised:
                    with admission: self.fail("admitted")
                # The seconds since the last admission, and the wait, are the parts a slow host may change.
                pattern = re.escape(message).replace(re.escape("{seconds}"), r"\d+")
                self.assertRegex(error.getvalue(), rf"heavy: waiting \([1-9]\d*s\): {pattern}\n")
                if message.startswith("a whole-host lane needs") and holders:
                    self.assertRegex(str(raised.exception), rf"^Resource queue busy on \S+: {pattern}; held by "
                                     r"whole \(slot0, slot1\); waited \d+s; nothing ran$")
                elif kind in ("exclusive", "wholeHost", "model") or message.startswith("it waits behind ordinary"):
                    # Work known to be running or queued only made it wait (#270).
                    self.assertRegex(str(raised.exception), rf"^Resource queue busy on \S+: {pattern}; waited \d+s; nothing ran$")
                    self.assertNotIn("orphan", str(raised.exception))
                else:
                    # Here the slots are held outside the guard, or the guard or an entry requires inspection.
                    self.assertRegex(str(raised.exception), rf"\({pattern}\); no lock was reclaimed.*; waited \d+s on \S+; nothing ran$")
                    self.assertIn("an orphan requires inspection", str(raised.exception))
                (line,) = [line for line in self.lines() if line["identity"] == admission.identity]
                self.assertEqual((line["event"], line["holders"], line["load"], line["busy"]),
                                 ("withdrawn", holders, 3.0, busy_read))
                self.assertEqual(line["wholeHost"], options.get("whole_host", False))
                blocker = kind
                if message.startswith("a whole-host lane needs"):
                    if holders:
                        blocker = "wholeHostHolding"
                    else:
                        blocker = {None: "guaranteedSlotsCpuUnknown", 10.0: "guaranteedSlotsCpuUnder",
                                   40.0: "guaranteedSlotsCpuAtLimit"}[busy_read]
                elif message.startswith("it waits behind ordinary"):
                    blocker = "ordinaryAhead"
                elif message.startswith("it waits behind a whole-host"):
                    blocker = "wholeHostAhead"
                elif message.startswith("it waits behind exclusive"):
                    blocker = "exclusiveHolding" if holders else "exclusiveAhead"
                self.assertEqual(line["wait"], {"refusals": {kind: 1}, "first": kind, "last": kind,
                                                "blockers": {blocker: 1},
                                                "load": {"last": 3.0, "max": 3.0},
                                                "busy": {"last": busy_read, "max": busy_read}, "memory": level})

    def test_a_dead_entry_is_freed_at_once_and_counted_in_no_refusal(self):
        # The dead entry the refusal table counted until #23, its owner's PID now another process's (this one's) and
        # with no process record, is freed by the next attempt instead, which nothing signals, and the exclusive
        # request it refused is admitted (the owner's decision, 2026-11-13, vocaro/queuekeeper#23).
        guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
        guard.parent.mkdir(parents=True, exist_ok=True)
        guard.write_text(json.dumps({"vocaroEngineering": 1, "owners": {"ended": {
            "pid": os.getpid(), "start": "Thu Jan  1 00:00:00 1970", "label": "ended", "exclusive": False}}}))
        directory = resources.slot_directory()
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "slot0").write_text(f"{os.getpid()} ended ended\n")
        with contextlib.redirect_stderr(StringIO()) as error, \
                resources.Admission("asked", exclusive=True, timeout=0) as admitted:
            self.assertEqual(list(json.loads(guard.read_text())["owners"]), [admitted.identity])
            self.assertEqual(admitted.counted, [])
        self.assertIn(f"heavy: reclaimed ended (PID {os.getpid()}), slot 0: its process has ended (its PID "
                      f"{os.getpid()} runs another process, started ", error.getvalue())
        (reclaimed,) = [line for line in self.lines() if line["event"] == "reclaimed"]
        self.assertEqual((reclaimed["identity"], reclaimed["process"], reclaimed["slots"], reclaimed["signaled"]),
                         ("ended", "ended", [0], []))
        (logged,) = [line for line in self.lines() if line["identity"] == admitted.identity and line["event"] == "admitted"]
        self.assertEqual((logged["reclaimed"], "stranded" in logged, "wait" in logged), (["ended"], False, False))

    def test_a_give_up_says_by_its_cause_which_mac_what_held_the_slots_the_wait_and_that_nothing_ran(self):
        # On 2026-11-07 a command behind running whole-host gates gave up with a message that suggested a broken lock (#270).
        from queuekeeper import offload_host
        os.environ.update({"HEAVY_BUSY_LIMIT": "40", "HEAVY_SETTLE_SECONDS": "0", "HEAVY_POLL_SECONDS": "0.05"})
        refused = lambda timeout=0, **options: resources.Admission("asked", timeout=timeout, **options)

        def gave_up(admission):
            with self.assertRaises(TimeoutError) as raised:
                with admission: self.fail("admitted")
            # A loaded host may take a second over an attempt; the wait itself is checked below.
            return re.sub(r"waited \d+s", "waited Ns", str(raised.exception))

        def held(stack, label, **options):
            admission = stack.enter_context(resources.Admission(label, timeout=0, **options))
            stack.enter_context(patch.dict(os.environ))
            os.environ.pop(resources.TOKEN)
            return admission

        def outside(stack, slot):
            """A slot held as a caller of the old slot API holds it, outside the guard."""
            _slot, fd = resources.take_slot(resources.slot_directory(), slot + 1, start=slot)
            os.write(fd, b"other holder\n")
            stack.callback(os.close, fd)

        limit = ("all 2 guaranteed slots are busy and so is every slot up to HEAVY_SLOTS_MAX=3 (Mac-A's limit, set in the "
                 "environment)")
        with patch.object(offload_host, "mac_name", return_value="Mac-A"), \
                patch.object(resources, "cpu_busy", return_value=(10.0, 15.0)), \
                patch.object(resources, "memory_level", return_value=1), contextlib.redirect_stderr(StringIO()):
            # Running admissions in every slot: an ordinary wait, naming each and its slots.
            with self.subTest("running admissions"), contextlib.ExitStack() as stack:
                for label in ("gate A", "gate B", "docs"): held(stack, label)
                said = gave_up(refused())
                self.assertEqual(said, f"Resource queue busy on Mac-A: {limit}; held by gate A (slot0), gate B (slot1), "
                                       "docs (slot2); waited Ns; nothing ran")
                # The time is the wait's own, not a constant.
                with self.assertRaisesRegex(TimeoutError, r"; waited [1-9]\d*s; nothing ran$"):
                    with refused(timeout=1): self.fail("admitted")
            # A whole-host lane holding the host, as on 2026-11-07, is named by the reason alone.
            with self.subTest("whole-host lane"), contextlib.ExitStack() as stack:
                held(stack, "ExampleApp gate", whole_host=True)
                self.assertEqual(gave_up(refused()), "Resource queue busy on Mac-A: it waits behind a whole-host lane "
                                                     "holding the host: ExampleApp gate; waited Ns; nothing ran")
            # The model's holder, running, is named once.
            with self.subTest("model held by a running admission"), contextlib.ExitStack() as stack:
                held(stack, "generate", model=True)
                self.assertEqual(gave_up(refused(model=True)), "Resource queue busy on Mac-A: the on-device model, one "
                                                               "run at a time, is held by generate; waited Ns; nothing ran")
            # The negative controls: the same limit with a lock no running admission vouches for keeps the orphan wording.
            orphan = (f"Resource queue busy or an orphan requires inspection ({limit}); no lock was reclaimed; "
                      "busy with no running admission named: ")
            with self.subTest("every slot unverified"), contextlib.ExitStack() as stack:
                for slot in range(3): outside(stack, slot)
                self.assertEqual(gave_up(refused()), orphan + "slot0, slot1, slot2; waited Ns on Mac-A; nothing ran")
            with self.subTest("one slot unverified beside running admissions"), contextlib.ExitStack() as stack:
                for label in ("gate A", "gate B"): held(stack, label)
                outside(stack, 2)
                self.assertEqual(gave_up(refused()), orphan + "slot2; waited Ns on Mac-A; nothing ran")
            # A slot file naming an entry that is gone from the guard vouches for nothing.
            with self.subTest("a slot naming an admission the guard no longer holds"), contextlib.ExitStack() as stack:
                for label in ("gate A", "gate B", "docs"): held(stack, label)
                guard = Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")
                written = guard.read_text()
                stack.callback(guard.write_text, written)
                recorded = json.loads(written)
                del recorded["owners"][next(identity for identity, owner in recorded["owners"].items()
                                            if owner["label"] == "docs")]
                guard.write_text(json.dumps(recorded))
                self.assertEqual(gave_up(refused()), orphan + "slot2; waited Ns on Mac-A; nothing ran")
            with self.subTest("model held outside the guard"), contextlib.ExitStack() as stack:
                fd = os.open(resources.slot_directory() / "model", os.O_RDWR | os.O_CREAT, 0o644)
                stack.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.ftruncate(fd, 0)
                self.assertEqual(gave_up(refused(model=True)),
                                 "Resource queue busy or an orphan requires inspection (the on-device model, one run "
                                 "at a time, is held by an unnamed holder); no lock was reclaimed; busy with no running "
                                 "admission named: model; waited Ns on Mac-A; nothing ran")

    def test_a_give_up_whose_locks_cannot_be_read_still_fails_as_a_timeout(self):
        # `qk run --if-free` tells a busy host by the TimeoutError (#270).
        self.hold(0, 1, 2)
        with patch.object(resources.Admission, "_holding", side_effect=PermissionError("no entry")), \
                contextlib.redirect_stderr(StringIO()), \
                self.assertRaisesRegex(TimeoutError, r"orphan requires inspection .*the locks, unread: no entry; waited \d+s"):
            with resources.Admission("refused", timeout=0): self.fail("admitted")

    def test_a_request_admitted_at_once_logs_no_wait_and_one_that_waited_logs_each_refusal_in_order(self):
        os.environ.update({"HEAVY_BUSY_LIMIT": "40", "HEAVY_SETTLE_SECONDS": "0"})
        conditions = {"busy": 10.0, "level": 1}
        real, attempts = resources.Admission._attempt, []
        # A busy CPU refuses the first attempt and memory pressure the next two; the fourth is admitted.
        sequence = [(90.0, 1), (20.0, 2), (30.0, 4), (15.0, 1)]
        def attempt(admission):
            conditions["busy"], conditions["level"] = sequence[len(attempts)]
            attempts.append(admission.label)
            return real(admission)
        base = {"time", "event", "identity", "pid", "kind", "label", "slots", "waited", "origin", "foreground"}
        origin = {"requester": "session", "session": "journal-control"}
        with patch.object(resources, "work_origin", return_value=origin), \
                patch.object(resources.os, "getloadavg", return_value=(2.0, 2.0, 2.0)), \
                patch.object(resources, "cpu_busy", side_effect=lambda *args, **kwargs: (conditions["busy"], 15.0)), \
                patch.object(resources, "memory_level", side_effect=lambda: conditions["level"]), \
                contextlib.redirect_stderr(StringIO()), resources.Admission("beside", timeout=0), patch.dict(os.environ):
            os.environ.pop(resources.TOKEN)
            with resources.Admission("at once", timeout=0) as once: pass
            self.hold(1)
            with patch.object(resources.Admission, "_attempt", attempt), resources.Admission("waited", timeout=stretched(30)) as waited:
                self.assertEqual([slot for slot, _fd in waited.descriptors], [2])
        lines = {line["identity"]: line for line in self.lines() if line["event"] == "admitted"}
        # Admitted at once: its origin and the holders, load and busy share it saw.
        self.assertEqual(set(lines[once.identity]), base | {"holders", "load", "busy"})
        self.assertEqual((lines[once.identity]["holders"], lines[once.identity]["load"], lines[once.identity]["busy"]),
                         (1, 2.0, 10.0))
        self.assertEqual(lines[once.identity]["origin"], origin)
        self.assertEqual(attempts, ["waited"] * 4)
        line = lines[waited.identity]
        self.assertEqual(set(line), base | {"holders", "load", "busy", "wait"})
        self.assertEqual(line["origin"], origin)
        self.assertEqual((line["holders"], line["load"], line["busy"]), (1, 2.0, 90.0))
        self.assertEqual(line["wait"], {"refusals": {"cpu": 1, "memory": 2}, "first": "cpu", "last": "memory",
                                        "blockers": {"cpu": 1, "memory": 2},
                                        "load": {"last": 2.0, "max": 2.0}, "busy": {"last": 15.0, "max": 90.0},
                                        "memory": 4})

    def test_lines_an_older_toolkit_wrote_still_read_and_a_wait_that_cannot_be_read_does_not(self):
        old = {"time": "2026-10-27T18:39:00+00:00", "event": "admitted", "identity": "a" * 32, "pid": 1, "kind": "heavy",
               "label": "ExampleLibrary gate", "slots": [0], "waited": 12.5}
        new = {**old, "holders": 3, "load": 412.3, "wait": {"refusals": {"load": 9}, "first": "load", "last": "load",
                                                             "load": {"last": 400.0, "max": 412.3}, "memory": 1}}
        for line in [old, {**old, "event": "withdrawn", "outcome": "timed-out"}, new,
                     {**new, "load": None, "wait": {**new["wait"], "load": {"last": None, "max": None}, "memory": None}}]:
            with self.subTest(line):
                entry = resources.read_entry(json.dumps(line))
                self.assertEqual({**entry, "time": entry["time"].isoformat()}, line)
        for broken in [{"load": "412.3"}, {"wait": []}, {"wait": {**new["wait"], "refusals": {}}},
                       {"wait": {**new["wait"], "refusals": {"load": "9"}}}, {"wait": {**new["wait"], "refusals": {"load": 0}}},
                       {"wait": {**new["wait"], "load": None}}, {"wait": {**new["wait"], "load": {"max": "high"}}}]:
            with self.subTest(broken):
                self.assertIsNone(resources.read_entry(json.dumps({**new, **broken})))

    def test_the_summary_counts_the_kinds_that_held_requests_back_and_the_loads_they_saw(self):
        def line(identity, event, kind, label, hour, **fields):
            return json.dumps({"time": f"2026-10-28T{hour:02d}:00:00+00:00", "event": event, "identity": identity,
                               "pid": 1, "kind": kind, "label": label, **fields})
        def wait(refusals, last, peak, memory=1):
            return {"refusals": refusals, "first": next(iter(refusals)), "last": list(refusals)[-1],
                    "load": {"last": last, "max": peak}, "memory": memory}
        lines = [
            # The load refused it twice as often as the slots did, so two thirds of its wait was behind the load.
            line("h1", "admitted", "heavy", "ExampleLibrary gate", 1, waited=300, holders=3, load=400.0,
                 wait=wait({"load": 200, "slots": 100}, 10.0, 858.0)),
            line("h1", "ended", "heavy", "ExampleLibrary gate", 2, outcome="released", held=600),
            # Admitted at once: its load counts, and it waited behind nothing.
            line("h2", "admitted", "heavy", "ExampleLibrary gate", 3, waited=0.01, holders=1, load=5.0),
            line("h2", "ended", "heavy", "ExampleLibrary gate", 3, outcome="released", held=60),
            line("h3", "withdrawn", "heavy", "tests", 4, outcome="timed-out", waited=6, holders=3, load=700.0,
                 wait=wait({"slots": 5}, 650.0, 752.0, 2)),
            # An older toolkit's lines: beside lines that say what a request saw, unrecorded.
            line("h4", "admitted", "heavy", "tests", 5, waited=120),
            line("h4", "ended", "heavy", "tests", 6, outcome="released", held=30),
            # A label with only an older toolkit's lines is summarized as before.
            line("h5", "admitted", "heavy", "old", 7, waited=0),
            line("h5", "ended", "heavy", "old", 7, outcome="released", held=10),
            # No load could be read while it waited.
            line("m1", "admitted", "model", "generate", 8, waited=60, holders=2, load=3.0,
                 wait=wait({"model": 60}, None, None, None)),
            line("m1", "ended", "model", "generate", 9, outcome="released", held=90),
            line("x1", "admitted", "exclusive", "bench", 10, waited=90, holders=1, load=2.0,
                 wait=wait({"legacy": 30, "guard": 60}, 2.0, 2.5)),
            line("x1", "ended", "exclusive", "bench", 11, outcome="released", held=1200)]
        entries = [resources.read_entry(text) for text in lines]
        self.assertNotIn(None, entries)
        heavy = ("4 admitted, 1 withdrawn (timed-out 1); waited mean 1m25s, max 5m00s; waited behind slots 2 (1m46s), "
                 "load 1 (3m20s), unrecorded 2 (2m00s); load when asked mean 368.3, max 700.0, while waiting max 858.0; "
                 "held mean 2m55s, max 10m00s, total 11m40s; ends released 4")
        model = ("1 admitted; waited mean 1m00s, max 1m00s; waited behind model 1 (1m00s); load when asked mean 3.0, max 3.0; "
                 "held mean 1m30s, max 1m30s, total 1m30s; ends released 1")
        exclusive = ("1 admitted; waited mean 1m30s, max 1m30s; waited behind guard 1 (1m00s), legacy 1 (30s); load when "
                     "asked mean 2.0, max 2.0, while waiting max 2.5; held mean 20m00s, max 20m00s, total 20m00s; ends released 1")
        self.assertEqual(resources.summarize(entries), [
            f"exclusive: {exclusive}", f"  bench: {exclusive}", f"model: {model}", f"  generate: {model}", f"heavy: {heavy}",
            "  ExampleLibrary gate: 2 admitted; waited mean 2m30s, max 5m00s; waited behind load 1 (3m20s), slots 1 (1m40s); load "
            "when asked mean 202.5, max 400.0, while waiting max 858.0; held mean 5m30s, max 10m00s, total 11m00s; ends released 2",
            "  tests: 1 admitted, 1 withdrawn (timed-out 1); waited mean 1m03s, max 2m00s; waited behind slots 1 (6s), "
            "unrecorded 1 (2m00s); load when asked mean 700.0, max 700.0, while waiting max 752.0; held mean 30s, max 30s, "
            "total 30s; ends released 1",
            "  old: 1 admitted; waited mean 0s, max 0s; held mean 10s, max 10s, total 10s; ends released 1"])
        # Without the lines that say what a request saw, the summary is what an older toolkit's log gave.
        self.assertTrue(all("waited behind" not in text and "load when asked" not in text
                            for text in resources.summarize([entries[index] for index in [5, 6, 7, 8]])))

    def test_eng_admissions_counts_the_legacy_refusals_an_older_toolkit_logged(self):
        # Admission once also waited while a gate held ExampleProject's former host lock, and logged those refusals as
        # legacy (#25). No attempt refuses with that kind now, and lines that record it are read and counted.
        identity = "a" * 32
        common = {"identity": identity, "pid": 1, "kind": "heavy", "label": "ExampleLibrary gate", "slots": [0]}
        log = Path(self.temp.name) / "copy.jsonl"
        log.write_text(json.dumps({"time": "2026-10-28T10:00:00+00:00", "event": "admitted", **common, "waited": 40,
                                   "holders": 1, "load": 2.0, "wait": {"refusals": {"legacy": 3, "slots": 1},
                                   "first": "legacy", "last": "slots", "load": {"last": 2.0, "max": 3.0}, "memory": 1}})
                       + "\n" + json.dumps({"time": "2026-10-28T10:05:00+00:00", "event": "ended", **common,
                                            "outcome": "released", "held": 300}) + "\n")
        with contextlib.redirect_stdout(StringIO()) as output:
            self.assertEqual(cli.main(["--project", self.temp.name, "admissions", "log", str(log)]), 0)
        summary = ("1 admitted; waited mean 40s, max 40s; waited behind legacy 1 (30s), slots 1 (10s); load when asked "
                   "mean 2.0, max 2.0, while waiting max 3.0; held mean 5m00s, max 5m00s, total 5m00s; ends released 1")
        self.assertEqual(output.getvalue().splitlines()[1:], ["Requests made at any time the log covers:",
                                                              f"heavy: {summary}", f"  ExampleLibrary gate: {summary}"])

    def test_admissions_wait_breakdown_reports_scope_and_nested_blockers_without_guessing_historical_data(self):
        log = Path(self.temp.name) / "copy.jsonl"
        common = {"time": "2026-11-20T10:00:00+00:00", "kind": "heavy", "label": "gate",
                  "pid": 1, "holders": 1, "event": "withdrawn", "outcome": "timed-out"}
        historical = {"refusals": {"slots": 1}, "load": {"max": None}}
        measured = {"refusals": {"slots": 4, "cpu": 1}, "load": {"max": None},
                    "blockers": {"ordinaryAhead": 1, "guaranteedSlotsCpuAtLimit": 2,
                                 "wholeHostHolding": 1, "cpu": 1}}
        lines = [{**common, "identity": "older", "waited": 60, "wait": historical},
                 {**common, "identity": "whole", "waited": 100, "wholeHost": True, "wait": measured},
                 {**common, "identity": "ordinary", "waited": 20, "wholeHost": False, "wait": historical}]
        log.write_text("".join(json.dumps(line) + "\n" for line in lines))
        with contextlib.redirect_stdout(StringIO()) as output:
            self.assertEqual(cli.main(["--project", self.temp.name, "admissions", "log", "--wait-breakdown", str(log)]), 0)
        self.assertIn("Wait time by blocker is estimated", output.getvalue())
        self.assertIn("whole-host: 0 admitted, 1 withdrawn (timed-out 1); waited mean 1m40s, max 1m40s; "
                      "waited behind cpu 1 (20s), guaranteed slots busy (CPU at or over limit) 1 (40s), "
                      "one-slot work queued ahead 1 (20s), whole-host work holding the Mac 1 (20s)", output.getvalue())
        self.assertIn("one-slot: 0 admitted, 1 withdrawn (timed-out 1); waited mean 20s, max 20s; "
                      "waited behind slots (detail unrecorded) 1 (20s)", output.getvalue())
        self.assertIn("scope unrecorded: 0 admitted, 1 withdrawn (timed-out 1); waited mean 1m00s, max 1m00s; "
                      "waited behind slots (detail unrecorded) 1 (1m00s)", output.getvalue())
        groups = dict(line.split(": ", 1) for line in output.getvalue().splitlines()[3:])
        self.assertIn("detailed blockers for 1 of 1 requests with refusals", groups["whole-host"])
        self.assertIn("detailed blockers for 0 of 1 requests with refusals", groups["scope unrecorded"])

    def test_admitted_wait_percentiles_exclude_withdrawals_and_report_detailed_blocker_coverage(self):
        common = {"time": "2026-11-20T10:00:00+00:00", "event": "admitted", "kind": "heavy", "pid": 1,
                  "label": "tests", "holders": 1}
        wait = {"refusals": {"slots": 2}, "load": {"max": None}}
        lines = [{**common, "identity": str(seconds), "waited": seconds} for seconds in (0, 2, 5, 10)]
        lines[1]["wait"] = {**wait, "blockers": {"ordinaryAhead": 2}}
        lines[2]["wait"] = {**wait, "blockers": {"ordinaryAhead": 1}}
        lines.append({**common, "identity": "withdrawal", "event": "withdrawn", "outcome": "timed-out",
                      "wholeHost": False, "waited": 100, "wait": wait})
        entries = [resources.read_entry(json.dumps(line)) for line in lines]

        summary, = resources.summarize(entries, wait_breakdown=True)
        self.assertIn("admitted waits p50 2s, p95 10s, max 10s", summary)
        self.assertIn("detailed blockers for 1 of 3 requests with refusals", summary)
        self.assertTrue(all("p95" not in line for line in resources.summarize(entries)))

    def test_wait_breakdown_counts_the_requests_refused_backfill_by_cause_across_joined_slices(self):
        """vocaro/queuekeeper#540: a request refused backfill is counted once under each cause that refused it."""
        base = {"kind": "heavy", "pid": 7, "wholeHost": False, "holders": 1, "load": 1.0, "label": "Alpha check"}

        def line(minutes, event, seconds, causes, identity, **more):
            wait = {"refusals": {"wholeHost": 4}, "blockers": {"wholeHostAhead": 4}, "first": "wholeHost",
                    "last": "wholeHost", "load": {"last": 1.0, "max": 2.0}, **({"backfillRefusals": causes} if causes else {})}
            return {**base, "time": f"2026-12-07T10:{minutes:02d}:00+00:00", "event": event, "waited": seconds,
                    "identity": identity, "wait": wait,
                    **({"outcome": "timed-out"} if event == "withdrawn" else {}), **more}
        lines = [line(1, "withdrawn", 30, {"runsPastFree": 4}, "a"),
                 line(2, "admitted", 30, {"runsPastFree": 1, "holderEndUnknown": 3}, "b"),
                 line(10, "admitted", 40, None, "c", pid=8)]
        entries = [resources.read_entry(json.dumps(each)) for each in lines]
        self.assertNotIn(None, entries)
        summary, = resources.summarize(entries, wait_breakdown=True)
        self.assertIn("refused backfill by a running job whose end cannot be estimated 1 (22s), "
                      "its usual time plus the margin runs past when the kept slots free 1 (38s)", summary)
        self.assertNotIn("refused backfill", resources.summarize(entries)[0])

    def test_wait_breakdown_joins_the_slices_of_one_wait_and_shows_each_whole_host_label(self):
        # A gate that waits while placed on other Macs logs each slice of about 30 s as a request that timed out (#232).
        base = {"kind": "heavy", "pid": 7, "wholeHost": True, "holders": 1, "load": 1.0}

        def slice_(minutes, event, seconds, blockers, **more):
            wait = {"refusals": dict(blockers), "blockers": dict(blockers), "first": "slots", "last": "slots",
                    "load": {"last": 1.0, "max": 2.0 * seconds}}
            return {**base, "time": f"2026-12-07T10:{minutes:02d}:00+00:00", "event": event, "waited": seconds,
                    "identity": f"s{minutes}", "label": "Alpha gate", "wait": wait,
                    **({"outcome": "timed-out"} if event == "withdrawn" else {}), **more}
        lines = [slice_(1, "withdrawn", 30, {"wholeHostAhead": 2}), slice_(2, "withdrawn", 30, {"wholeHostAhead": 1, "ordinaryAhead": 1}),
                 slice_(3, "admitted", 20, {"guaranteedSlotsCpuAtLimit": 1}),
                 # Another process's slice of the same label, and a slice that began long after the one before it: neither joins.
                 {**slice_(4, "withdrawn", 30, {"wholeHostAhead": 1}), "pid": 8, "identity": "other"},
                 slice_(30, "withdrawn", 30, {"wholeHostAhead": 1}, identity="late")]
        entries = [resources.read_entry(json.dumps(line)) for line in lines]
        self.assertNotIn(None, entries)
        whole, label = resources.summarize(entries, wait_breakdown=True)[:2]
        self.assertTrue(whole.startswith("whole-host: 1 admitted, 2 withdrawn (timed-out 2); waited mean 47s, max 1m20s; "), whole)
        self.assertIn("whole-host work queued ahead 3 (1m48s)", whole)
        self.assertIn("one-slot work queued ahead 1 (16s)", whole)
        self.assertIn("guaranteed slots busy (CPU at or over limit) 1 (16s)", whole)
        self.assertIn("admitted waits p50 1m20s, p95 1m20s, max 1m20s; detailed blockers for 3 of 3 requests with refusals", whole)
        self.assertEqual(label.split(": ", 1)[0], "  Alpha gate")
        # Without the breakdown each slice counts as the request it was logged as.
        self.assertIn("1 admitted, 4 withdrawn (timed-out 4)", resources.summarize(entries)[0])
