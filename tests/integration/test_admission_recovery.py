"""Recovery and removal of stranded admissions and reclamation of slots."""
import contextlib
from datetime import datetime, timedelta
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

import host_isolation
from host_isolation import stretched
from queuekeeper import cli, processes, resources
from test_support.admission import AdmissionCase, malformed_guards, mine


class RecoveryTests(AdmissionCase):
    """qk admissions recover removes a dead or uncertain entry once a census against its process record
    finds nothing of its commands still running (#61). A push keeper ended by an agent's task stop had left
    nothing running, and the host admitted no heavy work until its entry was removed by hand (2026-10-27)."""
    # Leaves a grandchild in its session but out of its group, orphaned before supervision first samples, as
    # a daemon a build starts between two samples is, then fails. The grandchild runs while its file does.
    ORPHAN = ("import os, sys, time\nfrom pathlib import Path\nhere = Path(sys.argv[1])\n"
              "if os.fork() == 0:\n    if os.fork() == 0:\n        os.setpgid(0, 0)\n"
              "        (here / 'orphan.tmp').write_text(str(os.getpid()))\n        (here / 'orphan.tmp').replace(here / 'orphan')\n"
              "        began = time.monotonic()\n"
              # It must outlive the test that ends it, however slowly the host runs it.
              f"        while (here / 'orphan').exists() and time.monotonic() - began < {stretched(120)}: time.sleep(0.05)\n"
              "    os._exit(0)\nos.wait()\nwhile not (here / 'orphan').exists(): time.sleep(0.01)\n"
              "(here / 'command').touch()\nraise SystemExit(5)\n")
    # The resource CLI, sampling only once its command is ready, so that what the command left first is never observed.
    UNOBSERVING = ("import sys, time\nfrom pathlib import Path\nfrom queuekeeper import processes, resources\n"
                   "here, real = Path(sys.argv[1]), processes.snapshot\n"
                   "def unobserved():\n    while not (here / 'command').exists(): time.sleep(0.01)\n    return real()\n"
                   "processes.snapshot = unobserved\nraise SystemExit(resources.main(sys.argv[2:]))\n")

    @property
    def guard(self):
        return Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")

    def owners(self):
        return json.loads(self.guard.read_text())["owners"] if self.guard.exists() else {}

    def recover(self, *owner):
        """qk admissions recover's status and what it printed."""
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()):
            status = cli.main(["--project", self.temp.name, "admissions", "recover", *owner])
        return status, output.getvalue()

    def until(self, condition, what, seconds=30):
        deadline = time.monotonic() + stretched(seconds)
        while not condition():
            self.assertLess(time.monotonic(), deadline, what)
            time.sleep(0.01)

    def environment(self):
        environment = {**os.environ, "PYTHONPATH": host_isolation.pythonpath()}
        environment.pop(resources.TOKEN, None)
        return environment

    def ended_process(self):
        """The PID and start of a process that has ended."""
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        start = resources.process_start(process.pid)
        process.kill()
        process.wait()
        return process.pid, start

    def stop_later(self, pid, start):
        """End this test's process at cleanup if it still runs as itself."""
        def end():
            if resources.process_start(pid) == start:
                with contextlib.suppress(ProcessLookupError): os.kill(pid, signal.SIGKILL)
        self.addCleanup(end)

    def end(self, pid, start):
        with contextlib.suppress(ProcessLookupError): os.kill(pid, signal.SIGKILL)
        self.until(lambda: resources.process_start(pid) != start, f"PID {pid} did not end")

    @staticmethod
    def recorded(record):
        """The (PID, start) pairs a process record holds so far; a line still being written is skipped."""
        found = set()
        for text in record.read_text().splitlines() if record.exists() else []:
            with contextlib.suppress(ValueError): found.update(map(tuple, json.loads(text).get("processes", [])))
        return found

    def stranded(self, record=None, live=False, **entry):
        """A guard entry whose owner has ended, with this process record: its identity. With live, an uncertain entry of
        this process, which still runs, as a stop being carried out leaves it: the only entry admission counts as
        stranded, since it frees one whose owner has ended at once (vocaro/queuekeeper#23)."""
        identity = uuid.uuid4().hex
        pid, start = (os.getpid(), resources.process_start(os.getpid())) if live else self.ended_process()
        if live: entry = {"uncertain": True, **entry}
        owners = self.owners()
        owners[identity] = {"pid": pid, "start": start, "label": "stranded", "exclusive": False, "model": False,
                            "admitted": "2026-10-27T10:00:00+00:00", **entry}
        resources.publish_guard(self.guard, {"vocaroEngineering": 1, "owners": owners})
        if record is not None:
            resources.record_path(self.guard, identity).write_text("".join(json.dumps(line) + "\n" for line in record))
        return identity

    def test_a_dead_owner_whose_recorded_processes_have_ended_is_removed_alone_and_the_next_admission_proceeds(self):
        marker = Path(self.temp.name) / "command.pids"
        # The command has a child in its own session, so that the census covers both.
        command = [sys.executable, "-c", "import os, pathlib, subprocess, sys, time\n"
                   "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], start_new_session=True)\n"
                   f"pathlib.Path({str(marker)!r}).write_text(f'{{os.getpid()}} {{child.pid}}')\ntime.sleep(120)"]
        for beside in [True, False]:
            with self.subTest(beside=beside), contextlib.redirect_stderr(StringIO()), contextlib.ExitStack() as stack:
                marker.unlink(missing_ok=True)
                live = stack.enter_context(resources.Admission("beside", timeout=0)) if beside else None
                owner = subprocess.Popen([sys.executable, "-m", "queuekeeper.resources", "--", *command],
                                         env=self.environment(), stderr=subprocess.DEVNULL)
                self.addCleanup(lambda owner=owner: owner.poll() is None and (owner.kill(), owner.wait()))
                self.until(lambda: marker.exists() and len(marker.read_text().split()) == 2, "the command never started")
                pids = list(map(int, marker.read_text().split()))
                starts = {pid: resources.process_start(pid) for pid in pids}
                for pid in pids: self.stop_later(pid, starts[pid])
                identity = next(identity for identity, entry in self.owners().items() if entry["pid"] == owner.pid)
                record = resources.record_path(self.guard, identity)
                self.until(lambda: {pid for pid, _start in self.recorded(record)} >= set(pids), "the record lacks the command")
                # A task stop's SIGKILL ends the admitting process; its command runs on in its own session.
                owner.kill()
                owner.wait()
                status, output = self.recover(str(owner.pid))
                self.assertEqual(status, 1, output)
                for pid in pids: self.assertIn(f"PID {pid} (a recorded process, still running)", output)
                self.assertIn(identity, self.owners())
                for pid in pids: self.end(pid, starts[pid])
                status, output = self.recover(str(owner.pid))
                self.assertEqual(status, 0, output)
                self.assertIn("Recovered", output)
                self.assertFalse(record.exists())
                if beside:
                    # Only that entry: the live one beside it stays, and the guard with it.
                    self.assertEqual(list(self.owners()), [live.identity])
                    stack.close()
                else:
                    # The last entry takes the guard with it.
                    self.assertFalse(self.guard.exists())
                    self.assertIn("and the guard with it", output)
                with resources.Admission("next", timeout=0): pass
                entries, unreadable = resources.read_log()
                self.assertEqual(unreadable, 0)
                (recovered,) = [entry for entry in entries if entry["event"] == "recovered" and entry["identity"] == identity]
                self.assertEqual((recovered["pid"], recovered["kind"], recovered["commands"]), (owner.pid, "heavy", 1))
                self.assertGreaterEqual(recovered["processes"], 2)
                # The admission it ended counts as recovered, not as unlogged.
                summary = resources.summarize([entry for entry in entries if entry["identity"] == identity])
                self.assertTrue(summary[0].endswith("ends recovered 1"), summary)

    # A supervised owner, as qk run is, killed before its first recorded command: it has started a helper in its own
    # process group, as a lane's setup can, and records nothing of it. Each run leads a session and group of its own.
    BEFORE_FIRST = ("import subprocess, sys, time\nfrom pathlib import Path\nfrom queuekeeper import resources\n"
                    "here = Path(sys.argv[1])\n"
                    "with resources.Admission('ExampleApp ways-in', timeout=0, supervised=True):\n"
                    "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
                    "    (here / 'child.tmp').write_text(str(child.pid))\n"
                    "    (here / 'child.tmp').replace(here / 'child')\n"
                    "    time.sleep(120)\n")

    def killed_before_first_command(self):
        """Admit a supervised owner that starts a child before its first recorded command, then SIGKILL the owner, as
        a task stop on its shell did on 2026-11-07 (#315): the owner's PID and identity and the child's PID and start."""
        here = Path(self.temp.name)
        (here / "child").unlink(missing_ok=True)
        owner = subprocess.Popen([sys.executable, "-c", self.BEFORE_FIRST, str(here)], env=self.environment(),
                                 stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(lambda: owner.poll() is None and (owner.kill(), owner.wait()))
        self.until(lambda: (here / "child").exists(), "the owner never started its child")
        child = int((here / "child").read_text())
        child_start = resources.process_start(child)
        self.stop_later(child, child_start)
        identity = next(identity for identity, entry in self.owners().items() if entry["pid"] == owner.pid)
        owner.kill()
        owner.wait()
        return owner.pid, identity, child, child_start

    def test_admission_with_no_opening_record_does_not_publish_a_guard_or_hold_slots(self):
        admission = resources.Admission("opening write fails", whole_host=True, timeout=0, supervised=True)
        publish = resources.publish_guard

        def fail_record(path, state):
            if path == admission.process_record:
                raise OSError("no space for the opening record")
            return publish(path, state)

        with patch.object(resources, "publish_guard", side_effect=fail_record):
            with self.assertRaisesRegex(RuntimeError, "opening process record; nothing ran"):
                with admission:
                    self.fail("admitted without an opening record")
        self.assertFalse(self.guard.exists())
        self.assertFalse(admission.process_record.exists())
        with resources.Admission("next gate", whole_host=True, timeout=0) as gate:
            self.assertEqual(list(self.owners()), [gate.identity])

    def test_the_cli_reports_a_failed_opening_record_as_no_admission(self):
        failure = resources.AdmissionRecordError("Cannot write the admission's opening process record; nothing ran")
        with contextlib.ExitStack() as stack, contextlib.redirect_stderr(StringIO()) as error, \
                patch.object(resources.Admission, "_open_record", side_effect=failure):
            self.assertEqual(cli.admitted_here(stack, "gate", "gate", 0, whole_host=True), resources.BUSY)
        self.assertIn(str(failure), error.getvalue())
        self.assertFalse(self.guard.exists())

    def test_an_interrupt_at_guard_publication_leaves_the_opening_record_for_recovery(self):
        admission = resources.Admission("interrupted", timeout=0, supervised=True)
        publish = resources.publish_guard

        def interrupt_after_publish(path, state):
            publish(path, state)
            if path == self.guard:
                raise KeyboardInterrupt

        with patch.object(resources, "publish_guard", side_effect=interrupt_after_publish):
            with self.assertRaises(KeyboardInterrupt):
                with admission:
                    self.fail("admitted after the interrupt")
        self.assertEqual(list(self.owners()), [admission.identity])
        opened = json.loads(admission.process_record.read_text())
        self.assertEqual((opened["admission"], opened["supervised"]), (admission.identity, True))

    def test_a_truncated_opening_record_cannot_prove_its_owner_ended_without_work(self):
        identity = self.stranded([])
        status, output = self.recover(identity)
        self.assertEqual(status, 1, output)
        self.assertIn("its process record is empty", output)
        self.assertIn(identity, self.owners())

    def test_an_owner_killed_before_its_first_command_is_recovered_once_nothing_it_started_runs(self):
        # On 2026-11-07 three lanes killed between admission and their first recorded command left entries with no
        # process record, which neither admission nor `qk admissions recover` would remove, and ExampleApp's gate
        # waited 86 min behind them (#315). Admission now writes the record, with the owner's process group, as it
        # adds the entry, and recovery checks that group for anything the owner started.
        owner, identity, child, child_start = self.killed_before_first_command()
        record = resources.record_path(self.guard, identity)
        (opened,) = [json.loads(text) for text in record.read_text().splitlines()]
        self.assertEqual((opened["admission"], opened["owner"][0], opened["group"], opened["session"], opened["supervised"]),
                         (identity, owner, owner, owner, True))
        # While its child runs, attended recovery leaves the entry.
        status, output = self.recover(str(owner))
        self.assertEqual(status, 1, output)
        self.assertIn(f"PID {child} (in its owner's process group {owner}, started since its owner)", output)
        self.assertIn(identity, self.owners())
        # Once nothing it started runs, attended recovery removes it.
        self.end(child, child_start)
        status, output = self.recover(str(owner))
        self.assertEqual(status, 0, output)
        self.assertIn(f"Recovered ExampleApp ways-in (PID {owner}): it ended before its first command, and nothing "
                      "started since it still runs in its process group or session", output)
        self.assertFalse(record.exists())
        self.assertFalse(self.guard.exists())
        entries, _unreadable = resources.read_log()
        (recovered,) = [entry for entry in entries if entry["event"] == "recovered" and entry["identity"] == identity]
        self.assertEqual((recovered.get("automatic"), recovered["commands"]), (None, 0))
        # Admission does not wait for it: an owner that has ended is freed at once, its child still running. The child
        # is in its group, not below a process proven the owner's, so it is not signaled (vocaro/queuekeeper#23).
        owner, identity, child, child_start = self.killed_before_first_command()
        with contextlib.redirect_stderr(StringIO()) as error, resources.Admission("next", exclusive=True, timeout=0) as admitted:
            self.assertEqual(list(self.owners()), [admitted.identity])
        self.assertIn(f"heavy: reclaimed ExampleApp ways-in (PID {owner})", error.getvalue())
        self.assertEqual(resources.process_start(child), child_start)
        entries, _unreadable = resources.read_log()
        (reclaimed,) = [entry for entry in entries if entry["event"] == "reclaimed" and entry["identity"] == identity]
        self.assertEqual((reclaimed["process"], reclaimed["signaled"]), ("ended", []))

    def test_an_owner_killed_before_its_first_command_whose_pid_was_reused_counts_as_ended(self):
        # PID 8641's entry read a start of 22:24 while an iOS simulator process started at 00:25 had its PID (#315).
        owner, identity, child, child_start = self.killed_before_first_command()
        self.end(child, child_start)
        reuser = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        self.addCleanup(lambda: reuser.poll() is None and (reuser.kill(), reuser.wait()))
        owners = self.owners()
        # Positive control: the PID with its own start is a live owner, whose entry stays.
        owners[identity].update(pid=reuser.pid, start=resources.process_start(reuser.pid))
        resources.publish_guard(self.guard, {"vocaroEngineering": 1, "owners": owners})
        status, output = self.recover(identity)
        self.assertEqual(status, 1, output)
        self.assertIn("still runs, so its entry stays", output)
        # The same PID with the dead owner's start is another process: the owner has ended.
        owners[identity]["start"] = "Thu Jan  1 00:00:00 1970"
        resources.publish_guard(self.guard, {"vocaroEngineering": 1, "owners": owners})
        status, output = self.recover(identity)
        self.assertEqual(status, 0, output)
        self.assertIn(f"Recovered ExampleApp ways-in (PID {reuser.pid}): it ended before its first command", output)
        self.assertFalse(self.guard.exists())
        self.assertIsNone(reuser.poll())

    def test_admission_frees_a_stranded_entry_whose_owner_has_ended_and_admits_the_request(self):
        # A task stop's SIGKILL stranded entries whose commands had all ended, and every session's heavy work on
        # the Macs waited until the owner removed them by hand (2026-11-01). Admission now frees such an entry
        # itself at once, marked uncertain or not, and logs it as reclaimed (vocaro/queuekeeper#23).
        for uncertain in [False, True]:
            with self.subTest(uncertain=uncertain), contextlib.ExitStack() as stack:
                error = stack.enter_context(contextlib.redirect_stderr(StringIO()))
                live = stack.enter_context(resources.Admission("beside", timeout=0))
                stack.enter_context(patch.dict(os.environ))
                os.environ.pop(resources.TOKEN)
                identity = self.stranded([{"command": "a", "argv": ["true"]}, {"command": "a", "settled": True}],
                                         **({"uncertain": True} if uncertain else {}))
                record = resources.record_path(self.guard, identity)
                with resources.Admission("next", timeout=0) as admitted:
                    self.assertEqual(set(self.owners()), {live.identity, admitted.identity})
                self.assertFalse(record.exists())
                self.assertIn("heavy: reclaimed stranded (PID ", error.getvalue())
                entries, _unreadable = resources.read_log()
                (reclaimed,) = [entry for entry in entries if entry["event"] == "reclaimed" and entry["identity"] == identity]
                self.assertEqual((reclaimed["process"], reclaimed["uncertain"], reclaimed["by"]["identity"]),
                                 ("ended", uncertain, admitted.identity))
        # An attended recovery's line does not say automatic.
        identity = self.stranded([{"command": "a", "argv": ["true"]}, {"command": "a", "settled": True}])
        self.assertEqual(self.recover(identity)[0], 0)
        entries, _unreadable = resources.read_log()
        (recovered,) = [entry for entry in entries if entry["event"] == "recovered" and entry["identity"] == identity]
        self.assertNotIn("automatic", recovered)

    def test_admission_leaves_an_uncertain_entry_whose_owner_still_runs_and_checks_it_again_later(self):
        identity = self.stranded([{"command": "a", "argv": ["sleep"]}], live=True)
        with contextlib.redirect_stderr(StringIO()), patch.dict(os.environ, {"HEAVY_RECOVER_SECONDS": "3600"}):
            # Counted as the slot it held, so exclusive work waits behind it (#89).
            with self.assertRaisesRegex(TimeoutError, re.escape("is uncertain and requires inspection (its owner still "
                                                                "runs), and is counted as slot 0")):
                with resources.Admission("refused", exclusive=True, timeout=0): self.fail("admitted")
            self.assertIn(identity, self.owners())
            waiting = resources.Admission("waiting", exclusive=True, timeout=0)
            self.assertFalse(waiting._attempt())
            # Its owner settles the entry as ended, as one whose stop has drained but whose process lingers: within
            # HEAVY_RECOVER_SECONDS it is not recovered again, so a census runs once a minute at most.
            with patch.object(resources, "reclaim", side_effect=AssertionError("checked again")):
                self.assertFalse(waiting._attempt())
            self.assertIn(identity, self.owners())
            # Once its owner has ended, the next attempt frees it at once (vocaro/queuekeeper#23).
            owners = self.owners()
            owners[identity]["pid"], owners[identity]["start"] = self.ended_process()
            resources.publish_guard(self.guard, {"vocaroEngineering": 1, "owners": owners})
            self.assertTrue(waiting._attempt())
            self.assertEqual(list(self.owners()), [waiting.identity])
            waiting.__exit__(None, None, None)
        self.assertFalse(self.guard.exists())

    def slot_names(self, slot, identity):
        """Write a slot's file as an admission writes the slots it holds, naming its holder's identity."""
        directory = resources.slot_directory()
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"slot{slot}").write_text(f"1 {identity} stranded\n")

    def test_a_stranded_entry_counts_as_the_slots_it_held_so_only_work_beyond_them_waits(self):
        # An entry recovery left refused every session's heavy work on its host (#89). It now counts as the slots
        # it held, its own slot here, which its slot file names; work within the free slots is admitted beside it,
        # and work beyond them, exclusive work among it, waits, with the entry and its slots named.
        os.environ["HEAVY_SLOTS_MAX"] = "2"
        # An uncertain entry whose owner still runs, with no process record or with one: they count alike. One whose
        # owner has ended is freed instead (vocaro/queuekeeper#23).
        why = "its owner still runs"
        for name, record in [("no record", None), ("recorded", [{"command": "a", "argv": ["true"]}])]:
            with self.subTest(name), contextlib.ExitStack() as stack:
                error = stack.enter_context(contextlib.redirect_stderr(StringIO()))
                self.guard.unlink(missing_ok=True)
                resources.log_path().unlink(missing_ok=True)
                identity = self.stranded(record, live=True)
                self.slot_names(1, identity)
                entry = self.owners()[identity]
                beside = stack.enter_context(resources.Admission("beside", timeout=0))
                stack.enter_context(patch.dict(os.environ))
                os.environ.pop(resources.TOKEN)
                # Within the free slots: admitted beside the entry, in the slot it does not hold.
                self.assertEqual([slot for slot, _fd in beside.descriptors], [0])
                counted = (f"the guard entry of stranded, PID {entry['pid']}, is uncertain and requires inspection ({why}), "
                           "and is counted as slot 1; `python3 scripts/qk admissions recover` lists it")
                self.assertIn(f"heavy: admitted beside a stranded entry: {counted}", error.getvalue())
                # Beyond them, and exclusive work: each waits, naming the entry and its slot.
                for options, reason in [({}, f"all 2 guaranteed slots are busy and {mine('HEAVY_SLOTS_MAX=2')} allows none "
                                             "beyond them"),
                                        ({"exclusive": True},
                                         f"exclusive work needs every slot up to {mine('HEAVY_SLOTS_MAX=2')} free, and 2 are "
                                         "busy")]:
                    refused = resources.Admission("beyond", timeout=0, **options)
                    with self.assertRaisesRegex(TimeoutError, re.escape(f"({reason}; {counted}); no lock was reclaimed")):
                        with refused: self.fail("admitted")
                    self.assertRegex(error.getvalue(), r"heavy: waiting \(\d+s\): " + re.escape(f"{reason}; {counted}\n"))
                    (line,) = [line for line in self.read() if line["identity"] == refused.identity]
                    self.assertEqual(line["wait"]["refusals"], {"stranded": 1})
                    self.assertEqual(line["stranded"], [{"identity": identity, "pid": entry["pid"], "label": "stranded",
                                                         "uncertain": True, "why": why, "slots": [1], "model": False}])
                (admitted,) = [line for line in self.read() if line["identity"] == beside.identity]
                self.assertEqual(admitted["stranded"][0]["slots"], [1])
                # Never removed, nor its record: its owner still runs.
                self.assertEqual(self.owners()[identity], entry)
                self.assertEqual(resources.record_path(self.guard, identity).exists(), record is not None)
                self.assertFalse(any(line["event"] == "recovered" for line in self.read()))
        # The negative control: without the stranded entry, the same request beyond the first is admitted in its slot.
        self.guard.unlink()
        with contextlib.redirect_stderr(StringIO()), resources.Admission("first", timeout=0), patch.dict(os.environ):
            os.environ.pop(resources.TOKEN)
            with resources.Admission("second", timeout=0) as second:
                self.assertEqual([slot for slot, _fd in second.descriptors], [1])
                self.assertEqual(second.counted, [])

    def read(self):
        entries, _unreadable = resources.read_log()
        return entries

    def test_a_stranded_exclusive_or_model_entry_counts_as_every_slot_or_the_model_it_held(self):
        os.environ["HEAVY_SLOTS_MAX"] = "2"
        cases = [({"exclusive": True, "model": True}, {}, "slots 0, 1 and the model",
                  f"all 2 guaranteed slots are busy and {mine('HEAVY_SLOTS_MAX=2')} allows none beyond them"),
                 ({"model": True}, {"model": True}, "slot 0 and the model",
                  "the on-device model, one run at a time, is counted as held")]
        for entry, options, held, reason in cases:
            with self.subTest(held), contextlib.redirect_stderr(StringIO()):
                self.guard.unlink(missing_ok=True)
                identity = self.stranded(live=True, **entry)
                counted = (f"the guard entry of stranded, PID {self.owners()[identity]['pid']}, is uncertain and requires "
                           f"inspection (its owner still runs), and is counted as {held}")
                with self.assertRaisesRegex(TimeoutError, re.escape(f"({reason}; {counted}; `python3 scripts/qk")):
                    with resources.Admission("refused", timeout=0, **options): self.fail("admitted")
                self.assertIn(identity, self.owners())
        # The positive control: a stranded model entry holds back no heavy work that does not use the model.
        with contextlib.redirect_stderr(StringIO()), resources.Admission("heavy", timeout=0) as heavy:
            self.assertEqual([slot for slot, _fd in heavy.descriptors], [1])

    def test_an_exclusive_request_queued_behind_a_stranded_entry_holds_back_no_work_within_the_free_slots(self):
        # The exclusive request cannot be admitted until the entry is recovered, so it holds nothing back meanwhile.
        queue = resources.slot_directory() / "exclusive-queue.json"
        queue.parent.mkdir(parents=True, exist_ok=True)
        queued = {"vocaroEngineering": 1, "waiters": [{"identity": "ahead", "pid": os.getpid(),
                                                       "start": resources.process_start(os.getpid()), "label": "bench"}]}
        queue.write_text(json.dumps(queued))
        # The negative control: with no stranded entry, the queued request holds the work back.
        with contextlib.redirect_stderr(StringIO()), self.assertRaisesRegex(TimeoutError, "queued ahead of it: bench"):
            with resources.Admission("held back", timeout=0): self.fail("admitted")
        identity = self.stranded(live=True)
        with contextlib.redirect_stderr(StringIO()), resources.Admission("beside", timeout=0) as beside:
            self.assertEqual([slot for slot, _fd in beside.descriptors], [1])
        self.assertIn(identity, self.owners())
        self.assertEqual(json.loads(queue.read_text()), queued)

    def test_a_whole_host_request_queued_behind_a_stranded_guaranteed_slot_holds_back_no_work(self):
        # It cannot be admitted until an entry counted as a guaranteed slot is recovered, so it holds nothing back
        # meanwhile; an entry counted beyond the guaranteed slots does not stop it, so it still keeps them (#174).
        queue = resources.slot_directory() / resources.QUEUE
        queue.parent.mkdir(parents=True, exist_ok=True)
        queued = {"vocaroEngineering": 1, "waiters": [{"identity": "ahead", "pid": os.getpid(), "label": "gate",
                                                       "start": resources.process_start(os.getpid()), "wholeHost": True,
                                                       "seen": time.time() + 3600}]}
        queue.write_text(json.dumps(queued))
        # The negative control: with no stranded entry, the queued request keeps the guaranteed slots.
        with patch.dict(os.environ, {"HEAVY_SLOTS_MAX": "2"}), contextlib.redirect_stderr(StringIO()), \
                self.assertRaisesRegex(TimeoutError, "kept for a whole-host lane queued ahead of it: gate"):
            with resources.Admission("held back", timeout=0): self.fail("admitted")
        beyond = self.stranded(live=True)
        (resources.slot_directory() / "slot2").write_text(f"1 {beyond} stranded\n")
        with contextlib.redirect_stderr(StringIO()), \
                self.assertRaisesRegex(TimeoutError, "every slot is kept for a whole-host lane queued ahead of it: gate; .*"
                                                     "is counted as slot 2"):
            with resources.Admission("still held back", timeout=0): self.fail("admitted")
        guaranteed = self.stranded(live=True)
        with contextlib.redirect_stderr(StringIO()), resources.Admission("beside", timeout=0) as beside:
            self.assertEqual([slot for slot, _fd in beside.descriptors], [1])
        self.assertEqual({beyond, guaranteed} - set(self.owners()), set())
        self.assertEqual(json.loads(queue.read_text()), queued)

    def test_an_uncertain_entry_stays_while_a_process_runs_in_a_recorded_session_and_goes_once_it_ends(self):
        here = Path(self.temp.name)
        # To a file: the orphan keeps what it inherited open, so a pipe would not close until it ends.
        with (here / "owner.log").open("w") as log:
            subprocess.run([sys.executable, "-c", self.UNOBSERVING, str(here), "--", sys.executable, "-c", self.ORPHAN,
                            str(here)], env=self.environment(), stdout=subprocess.DEVNULL, stderr=log,
                           timeout=stretched(120))
        orphan = int((here / "orphan").read_text())
        born = resources.process_start(orphan)
        self.stop_later(orphan, born)
        # The run's own census found the orphan and left the entry uncertain; its owner has ended.
        self.assertIn(f"PID {orphan} (group {orphan}, session ", (here / "owner.log").read_text())
        ((identity, entry),) = self.owners().items()
        self.assertTrue(entry["uncertain"])
        record = resources.record_path(self.guard, identity)
        # The orphan was never observed: only the command's session holds it.
        self.assertNotIn(orphan, {pid for pid, _start in self.recorded(record)})
        status, output = self.recover()
        self.assertEqual(status, 0, output)
        self.assertIn(f"{identity} {' '.join(entry['label'].split())[:resources.LABEL_LIMIT]}: PID {entry['pid']}, admitted ", output)
        self.assertIn("uncertain, and its owner has ended; a process record", output)
        for name in [identity, str(entry["pid"])]:
            status, output = self.recover(name)
            self.assertEqual(status, 1, output)
            self.assertIn(f"PID {orphan} (group {orphan}, session ", output)
            self.assertIn("still run, so its entry stays", output)
            self.assertEqual(list(self.owners()), [identity])
        (here / "orphan").unlink()
        self.until(lambda: resources.process_start(orphan) != born, "the orphan did not end")
        status, output = self.recover(identity)
        self.assertEqual(status, 0, output)
        self.assertFalse(self.guard.exists())
        self.assertFalse(record.exists())

    def test_a_live_owners_entry_is_never_touched_whatever_is_asked(self):
        with contextlib.redirect_stderr(StringIO()), resources.Admission("live", timeout=0) as live:
            # A command whose end the record settled, so that only the owner's life keeps the entry.
            self.assertEqual(processes.supervise([sys.executable, "-c", "pass"], cwd=self.temp.name), 0)
            for uncertain in [False, True]:
                with self.subTest(uncertain=uncertain):
                    # A stop being carried out marks the entry uncertain while the owner still runs.
                    if uncertain: live.interrupted()
                    owners = self.owners()
                    status, output = self.recover()
                    self.assertEqual(status, 0, output)
                    if uncertain:
                        self.assertIn(f"{live.identity} live: PID {os.getpid()}, admitted ", output)
                        self.assertIn("uncertain, and its owner still runs; a process record", output)
                    else:
                        self.assertIn("No entry of", output)
                    for name in [str(os.getpid()), live.identity]:
                        status, output = self.recover(name)
                        self.assertEqual(status, 1, output)
                        self.assertIn(f"live (PID {os.getpid()}) still runs, so its entry stays", output)
                        self.assertEqual(self.owners(), owners)
        self.assertFalse(self.guard.exists())
        # An owner that neither ps nor the kernel can read is taken as running; one whose PID another process has,
        # as ended, whether ps or, when ps cannot say, the kernel reads the other start (vocaro/queuekeeper#23).
        with patch.object(resources.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "")):
            with patch.object(resources, "kernel_start", side_effect=OSError("the kernel would not say")):
                self.assertFalse(resources.ended({"pid": os.getpid(), "start": "Thu Jan  1 00:00:00 1970"}))
            if sys.platform == "darwin":
                self.assertTrue(resources.ended({"pid": os.getpid(), "start": "Thu Jan  1 00:00:00 1970"}))
                self.assertFalse(resources.ended({"pid": os.getpid(), "start": resources.kernel_start(os.getpid())}))
        self.assertTrue(resources.ended({"pid": os.getpid(), "start": "Thu Jan  1 00:00:00 1970"}))
        self.assertTrue(resources.ended({"pid": self.ended_process()[0], "start": "Thu Jan  1 00:00:00 1970"}))

    def test_an_entry_without_a_process_record_it_can_trust_is_left_for_a_check_by_hand(self):
        # A toolkit before #61 recorded no admission time and no process record.
        pid, start = self.ended_process()
        older = {"pid": pid, "start": start, "label": "gate", "exclusive": False, "model": False}
        resources.publish_guard(self.guard, {"vocaroEngineering": 1, "owners": {"older": older}})
        status, output = self.recover()
        self.assertIn(f"older gate: PID {pid}, its owner started ", output)
        self.assertIn("its owner has ended; no process record", output)
        status, output = self.recover("older")
        self.assertEqual(status, 1, output)
        self.assertIn("gate (PID {}) has no process record, so its entry stays".format(pid), output)
        self.assertIn("check by hand that nothing its owner started still runs", output)
        self.assertIn("admissions remove OWNER --why TEXT", output)
        self.assertEqual(self.owners(), {"older": older})
        self.guard.unlink()
        # A caller that runs its own commands without recording them, as an older push keeper does, leaves none either.
        holder =("import sys\nfrom queuekeeper import resources\n"
                  "with resources.Admission('warm push 0123abc', timeout=0):\n    print(flush=True)\n    sys.stdin.read()\n")
        with subprocess.Popen([sys.executable, "-c", holder], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, env=self.environment()) as killed:
            self.assertEqual(killed.stdout.readline(), "\n")
            killed.kill()
            killed.wait()
        status, output = self.recover(str(killed.pid))
        self.assertEqual(status, 1, output)
        self.assertIn("has no process record", output)
        self.assertIn("runs its own commands without recording them, as an older push keeper does", output)
        self.assertIn("owner.json", output)
        self.assertEqual(len(self.owners()), 1)
        self.guard.unlink()
        # A record cut short, and one that began a command it never named, cannot vouch for it.
        root, root_start = self.ended_process()
        for record, reason in [
            (None, "cannot be read"),
            ([{"command": "a", "closed": [[root, float("nan")]]}], "cannot be read"),
            ([{"command": "b", "argv": ["swift", "test"]}], "may have started"),
        ]:
            with self.subTest(reason):
                identity = self.stranded([{"command": "a", "argv": ["swift"]}, {"command": "a", "root": root},
                                          {"command": "a", "processes": [[root, root_start]], "spaces": []},
                                          {"command": "a", "settled": "exited"}] + (record or []))
                if record is None:
                    with resources.record_path(self.guard, identity).open("a") as stream: stream.write('{"command": "b", "pro')
                status, output = self.recover(identity)
                self.assertEqual(status, 1, output)
                self.assertIn("process record cannot vouch for every command", output)
                self.assertIn(reason, output)
                self.assertIn(identity, self.owners())
                self.guard.unlink()

    def remove(self, owner, *why):
        """qk admissions remove's status and what it printed."""
        with contextlib.redirect_stdout(StringIO()) as output, contextlib.redirect_stderr(StringIO()) as error:
            try: status = cli.main(["--project", self.temp.name, "admissions", "remove", owner, *why])
            except SystemExit as exit: status = exit.code
        return status, output.getvalue() + error.getvalue()

    def killed_leader(self):
        """A process leading a group and session of its own, killed after starting a child in both: its PID and start,
        and its child's."""
        here = Path(self.temp.name)
        (here / "child").unlink(missing_ok=True)
        leader = subprocess.Popen([sys.executable, "-c", "import subprocess, sys, time\nfrom pathlib import Path\n"
                                   "here = Path(sys.argv[1])\n"
                                   f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep({stretched(120)})'])\n"
                                   "(here / 'child.tmp').write_text(str(child.pid))\n(here / 'child.tmp').replace(here / 'child')\n"
                                   f"time.sleep({stretched(120)})", str(here)], start_new_session=True)
        self.addCleanup(lambda: leader.poll() is None and (leader.kill(), leader.wait()))
        self.until(lambda: (here / "child").exists(), "the leader never started its child")
        child = int((here / "child").read_text())
        child_start = resources.process_start(child)
        self.stop_later(child, child_start)
        start = resources.process_start(leader.pid)
        leader.kill()
        leader.wait()
        return leader.pid, start, child, child_start

    def test_an_entry_recovery_cannot_prove_finished_is_removed_by_hand_once_nothing_its_owner_started_runs(self):
        # The owner's decision of 2026-11-08 (#315): an entry with no process record, or one that cannot vouch for every
        # command, is removed by a command of its own, which runs the census it can first and refuses while anything the
        # owner started still runs. Before it, a person edited the guard by hand.
        sleeper = subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({stretched(120)})"])
        self.addCleanup(lambda: sleeper.poll() is None and (sleeper.kill(), sleeper.wait()))
        sleeper_start = resources.process_start(sleeper.pid)
        cases = [
            # An older toolkit's entry, with no record: only a group or session its owner led can be checked.
            ("no record", lambda pid, start: None, resources.UNRECORDED),
            # A caller that runs its own commands unrecorded: its admission line names the owner's group.
            ("unrecorded", lambda pid, start: [{"admission": "x", "owner": [pid, start], "group": pid, "session": pid,
                                                "ancestors": [], "supervised": False}], resources.UNRECORDED),
            # A command whose process the record never named, beside a recorded process that still runs.
            ("unvouched", lambda pid, start: [{"command": "a", "argv": ["swift", "test"]},
                                              {"command": "b", "argv": ["sleep"]},
                                              {"command": "b", "processes": [[sleeper.pid, sleeper_start]]}],
             resources.UNVOUCHED),
        ]
        for name, record, unproven in cases:
            with self.subTest(name):
                self.guard.unlink(missing_ok=True)
                owner, start, child, child_start = self.killed_leader()
                identity = uuid.uuid4().hex
                entry = {"pid": owner, "start": start, "label": f"lane {name}", "exclusive": False, "model": False}
                resources.publish_guard(self.guard, {"vocaroEngineering": 1, "owners": {identity: entry}})
                lines = record(owner, start)
                path = resources.record_path(self.guard, identity)
                if lines is not None:
                    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
                # Recovery leaves it, and says to remove it by hand with the new command.
                status, output = self.recover(identity)
                self.assertEqual(status, 1, output)
                self.assertIn(f"admissions remove OWNER --why TEXT", output)
                # A removal without a reason is refused by its parser, and an empty one by the command.
                status, output = self.remove(identity)
                self.assertEqual(status, 2, output)
                self.assertIn("--why", output)
                status, output = self.remove(identity, "--why", "  ")
                self.assertEqual(status, 1, output)
                self.assertIn(identity, self.owners())
                # Negative control: what the owner started still runs, so it is named and nothing is removed.
                status, output = self.remove(str(owner), "--why", "checked")
                self.assertEqual(status, 1, output)
                self.assertIn(f"PID {child} (in its owner's process group {owner}, started since its owner)", output)
                if name == "unvouched":
                    self.assertIn(f"PID {sleeper.pid} (a recorded process, still running)", output)
                    sleeper.kill()
                    sleeper.wait()
                self.assertIn("Nothing was removed.", output)
                self.assertEqual(self.owners(), {identity: entry})
                self.assertEqual(path.exists(), lines is not None)
                self.assertFalse(any(line["event"] == "recovered" and line["identity"] == identity for line in self.read()))
                self.end(child, child_start)
                status, output = self.remove(identity, "--why", "ps shows nothing of lane " + name)
                self.assertEqual(status, 0, output)
                self.assertIn(f"Removed lane {name} (PID {owner}) by hand: {unproven}", output)
                self.assertIn("and the guard with it", output)
                self.assertFalse(self.guard.exists())
                self.assertFalse(path.exists())
                (removed,) = [line for line in self.read() if line["event"] == "recovered" and line["identity"] == identity]
                self.assertEqual((removed["pid"], removed["byHand"], removed["unproven"], removed["why"]),
                                 (owner, True, unproven, "ps shows nothing of lane " + name))
                self.assertNotIn("automatic", removed)

    def test_removal_by_hand_leaves_a_live_owner_and_recovers_a_provably_finished_entry(self):
        # A live owner's entry is never removed, by recovery or by hand.
        live = {"pid": os.getpid(), "start": resources.process_start(os.getpid()), "label": "live", "exclusive": False,
                "model": False}
        resources.publish_guard(self.guard, {"vocaroEngineering": 1, "owners": {"live": live}})
        status, output = self.remove("live", "--why", "checked")
        self.assertEqual(status, 1, output)
        self.assertIn("live (PID {}) still runs, so its entry stays".format(os.getpid()), output)
        self.assertEqual(self.owners(), {"live": live})
        # An unknown owner changes nothing.
        status, output = self.remove("nobody", "--why", "checked")
        self.assertEqual(status, 1, output)
        self.assertIn("has the PID or identity nobody; nothing was changed", output)
        self.guard.unlink()
        # A provably finished entry is recovered, as `qk admissions recover` would, and logged as recovery logs it.
        identity = self.stranded([{"command": "a", "argv": ["true"]}, {"command": "a", "settled": "exited"}])
        status, output = self.remove(identity, "--why", "checked")
        self.assertEqual(status, 0, output)
        self.assertIn("Recovered stranded", output)
        self.assertFalse(self.guard.exists())
        (recovered,) = [line for line in self.read() if line["event"] == "recovered" and line["identity"] == identity]
        self.assertNotIn("byHand", recovered)

    def test_the_census_skips_an_id_that_is_now_a_live_processs_pid_and_checks_no_settled_command(self):
        # A process that leads a group and session of its own, with a child in both.
        # Both outlive the test that ends them, however slowly the host runs it.
        leader = subprocess.Popen([sys.executable, "-c", "import subprocess, sys, time\n"
                                   f"subprocess.Popen([sys.executable, '-c', 'import time; time.sleep({stretched(60)})'])\n"
                                   f"time.sleep({stretched(60)})"],
                                  start_new_session=True)
        def end():
            with contextlib.suppress(ProcessLookupError): os.killpg(leader.pid, signal.SIGKILL)
            leader.wait()
        self.addCleanup(end)
        self.until(lambda: any(group == leader.pid and pid != leader.pid
                               for pid, (_parent, group, _birth) in processes.snapshot().items()), "the child never started")
        born = " ".join(resources.process_start(leader.pid).split())
        root, root_start = self.ended_process()
        command = [{"command": "a", "argv": ["xcodebuild"]}, {"command": "a", "root": root, "spaces": [root]},
                   {"command": "a", "processes": [[root, root_start]], "spaces": []}]
        cases = [
            # The command used group and session leader.pid, which ended before another process took that PID.
            ("taken over", command + [{"command": "a", "spaces": [leader.pid]}], 0),
            # The command's own process still runs there: a negative control.
            ("its own", command + [{"command": "a", "processes": [[leader.pid, born]], "spaces": [leader.pid]}], 1),
            # A command the record settled was confirmed ended, so nothing of it is checked.
            ("settled", command + [{"command": "a", "processes": [[leader.pid, born]], "spaces": [leader.pid]},
                                   {"command": "a", "settled": "exited"}], 0)]
        for name, record, expected in cases:
            with self.subTest(name):
                identity = self.stranded(record)
                status, output = self.recover(identity)
                self.assertEqual(status, expected, output)
                self.assertEqual(identity in self.owners(), bool(expected))
                if expected: self.assertIn(f"PID {leader.pid} (a recorded process, still running)", output)
                self.guard.unlink(missing_ok=True)

    def test_recovery_checks_process_birth_against_each_commands_recorded_close_times(self):
        closing = datetime(2026, 11, 7, 12).timestamp()
        born = time.strftime(processes.STARTED, time.localtime(closing + 60))
        listing = {201: (1, 200, born)}
        first = [{"command": "a", "argv": ["swift"]}, {"command": "a", "root": 100, "spaces": [100, 200]}]
        second = [{"command": "b", "argv": ["swift"]}, {"command": "b", "root": 101, "spaces": [101, 200]}]
        closed = {"command": "a", "closed": [[200, closing]]}
        cases = [
            ("reused group", first + [closed], 0),
            ("older or partial record", first, 1),
            ("born before close", first + [{"command": "a", "closed": [[200, closing + 120]]}], 1),
            ("reopened group", first + [closed, {"command": "a", "closed": [[200, None]]}], 1),
            ("other command lacks close time", first + [closed] + second, 1),
            ("other command closed it later", first + [closed] + second
             + [{"command": "b", "closed": [[200, closing + 120]]}], 1),
            ("other command settled", first + [closed] + second + [{"command": "b", "settled": "exited"}], 0),
        ]
        with patch.object(processes, "snapshot", return_value=listing), patch.object(processes, "session", return_value=1):
            for name, record, expected in cases:
                with self.subTest(name):
                    identity = self.stranded(record)
                    status, output = self.recover(identity)
                    self.assertEqual(status, expected, output)
                    self.assertEqual(identity in self.owners(), bool(expected))
                    if expected: self.assertIn("PID 201 (group 200, session 1)", output)

    def test_supervision_in_an_admission_records_each_command_and_release_removes_the_record(self):
        here = Path(self.temp.name)
        child = here / "child"
        nested = [sys.executable, "-m", "queuekeeper.resources", "--", sys.executable, "-c", "pass"]
        with contextlib.redirect_stderr(StringIO()), patch.dict(os.environ, {"PYTHONPATH": host_isolation.pythonpath()}):
            with resources.Admission("recorded", timeout=0) as admission:
                # The grandchild, in a session of its own, stays until the record lists it, so that a sample a
                # busy host delays still finds it (#215); a census that never records it fails at the bound.
                grandchild = ("import json, os, pathlib, time\n"
                              f"record, began = pathlib.Path({str(admission.process_record)!r}), time.monotonic()\n"
                              "def recorded():\n"
                              "    for text in record.read_text().splitlines() if record.exists() else []:\n"
                              "        try: line = json.loads(text)\n"
                              "        except ValueError: continue\n"
                              "        if any(pid == os.getpid() for pid, _start in line.get('processes', [])): return True\n"
                              "    return False\n"
                              f"while not recorded() and time.monotonic() - began < {stretched(60)}: time.sleep(0.01)\n")
                command = [sys.executable, "-c", "import pathlib, subprocess, sys\n"
                           f"process = subprocess.Popen([sys.executable, '-c', {grandchild!r}], start_new_session=True)\n"
                           f"pathlib.Path({str(child)!r}).write_text(str(process.pid))\nprocess.wait()"]
                self.assertEqual(processes.supervise(command, cwd=here), 0)
                # A nested admission in another process reuses this one and writes nothing to its record.
                self.assertEqual(processes.supervise(nested, cwd=here), 0)
                opened, *lines = [json.loads(text) for text in admission.process_record.read_text().splitlines()]
            self.assertFalse(admission.process_record.exists())
            self.assertFalse(self.guard.exists())
        # The admission line comes first, written as the entry is added: the owner, its group and session (#315).
        self.assertEqual({key: opened[key] for key in ("admission", "owner", "group", "session", "supervised")},
                         {"admission": admission.identity, "owner": [os.getpid(), resources.process_start(os.getpid())],
                          "group": os.getpgid(0), "session": os.getsid(0), "supervised": False})
        self.assertEqual(opened["ancestors"][0], [os.getppid(), " ".join(resources.process_start(os.getppid()).split())])
        first, second = list(dict.fromkeys(line["command"] for line in lines))
        mine = [line for line in lines if line["command"] == first]
        # The command before it starts, then its root, its processes and their groups and sessions, then its end.
        self.assertEqual(mine[0], {"command": first, "argv": command})
        root = mine[1]["root"]
        self.assertEqual(mine[1], {"command": first, "root": root, "spaces": [root]})
        pid = int(child.read_text())
        seen = {pid for line in mine for pid, _start in line.get("processes", [])}
        self.assertEqual(seen, {root, pid})
        self.assertIn(pid, {space for line in mine for space in line.get("spaces", [])})
        self.assertIn(pid, {space for line in mine for space, moment in line.get("closed", []) if moment is not None})
        self.assertEqual(mine[-1], {"command": first, "settled": "exited"})
        self.assertEqual([line for line in lines if line["command"] == second][-1], {"command": second, "settled": "exited"})
        self.assertEqual(lines[-1]["command"], second)
        # Supervision outside admission records nothing.
        self.assertEqual(processes.supervise([sys.executable, "-c", "pass"], cwd=here), 0)
        self.assertEqual(sorted(self.guard.parent.glob(self.guard.name + "*")), [])
        # A line that cannot be written removes the record and ends recording, so that no record lacks a line.
        with contextlib.redirect_stderr(StringIO()) as error, resources.Admission("unwritten", timeout=0) as admission:
            admission.observe({"command": "a", "argv": []})
            self.assertTrue(admission.process_record.exists())
            with patch.object(resources.os, "write", return_value=0): admission.observe({"command": "a", "root": 1})
            self.assertFalse(admission.process_record.exists())
            admission.observe({"command": "b", "argv": []})
            self.assertFalse(admission.process_record.exists())
        self.assertEqual(error.getvalue().count("heavy: the process record was not written"), 1, error.getvalue())

    def test_a_caller_that_supervises_its_own_command_and_records_it_with_observe_is_recovered_as_supervisions(self):
        # ExampleProject's push keeper runs its commands without processes.supervise and writes only the lines
        # an external supervisor writes, so that is all this owner writes.
        here = Path(self.temp.name)
        keeper = ("import subprocess, sys, time\nfrom pathlib import Path\nfrom queuekeeper import resources\n"
                  "here = Path(sys.argv[1])\n"
                  "with resources.Admission('warm push 0123abc', timeout=0) as admission:\n"
                  "    note = lambda **seen: admission.observe({'command': '3', **seen})\n"
                  "    argv = [sys.executable, '-c', 'import time; time.sleep(120)']\n"
                  "    note(argv=argv)\n"
                  "    child = subprocess.Popen(argv, start_new_session=True)\n"
                  "    note(root=child.pid, spaces=[child.pid])\n"
                  "    note(processes=[[child.pid, resources.process_start(child.pid)]], spaces=[])\n"
                  "    (here / 'command.tmp').write_text(str(child.pid))\n"
                  "    (here / 'command.tmp').replace(here / 'command')\n"
                  "    time.sleep(120)\n")
        owner = subprocess.Popen([sys.executable, "-c", keeper, str(here)], env=self.environment(),
                                 stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: owner.poll() is None and (owner.kill(), owner.wait()))
        self.until(lambda: (here / "command").exists(), "the command never started")
        pid = int((here / "command").read_text())
        start = resources.process_start(pid)
        self.stop_later(pid, start)
        ((identity, entry),) = self.owners().items()
        self.assertEqual(entry["pid"], owner.pid)
        owner.kill()
        owner.wait()
        status, output = self.recover(str(owner.pid))
        self.assertEqual(status, 1, output)
        self.assertIn(f"PID {pid} (a recorded process, still running)", output)
        self.assertIn(identity, self.owners())
        self.end(pid, start)
        status, output = self.recover(str(owner.pid))
        self.assertEqual(status, 0, output)
        self.assertIn("Recovered warm push 0123abc", output)
        self.assertFalse(self.guard.exists())
        self.assertFalse(resources.record_path(self.guard, identity).exists())

    def test_a_guard_in_no_format_of_admissions_is_left_alone_and_admission_names_the_command_when_it_refuses(self):
        for text in ['{"vocaroEngineering": 1, "owners": {', '{"keeper": 123456, "checkoutLock": "/tmp/lock"}']:
            self.guard.write_text(text)
            for owner in [[], ["123456"]]:
                with self.subTest(text, owner=owner):
                    status, output = self.recover(*owner)
                    self.assertEqual(status, 1, output)
                    self.assertIn(f"{self.guard} is unreadable or not in admission's format. Recovery leaves it alone",
                                  output)
            self.assertEqual(self.guard.read_text(), text)
        self.guard.unlink()
        identity = self.stranded(admitted=(datetime.now().astimezone() - timedelta(hours=2)).isoformat(timespec="seconds"))
        # An uncertain entry whose owner still runs is counted, and admission names the command; the dead one beside it
        # admission would free (vocaro/queuekeeper#23), so the refusal is checked with the dead one set aside.
        dead = self.owners()
        self.guard.unlink()
        self.stranded(live=True)
        with contextlib.redirect_stderr(StringIO()) as error, self.assertRaisesRegex(TimeoutError, "qk admissions recover"):
            with resources.Admission("refused", exclusive=True, timeout=0): self.fail("admitted")
        self.assertIn("requires inspection (its owner still runs), and is counted as slot 0; "
                      "`python3 scripts/qk admissions recover` lists it", error.getvalue())
        resources.publish_guard(self.guard, {"vocaroEngineering": 1, "owners": dead})
        status, output = self.recover()
        self.assertEqual(status, 0, output)
        self.assertIn(f"1 entry of {self.guard} is dead or uncertain:", output)
        self.assertIn(f"{identity} stranded: PID {self.owners()[identity]['pid']}, admitted 2h00m ago, its owner has "
                      "ended; no process record", output)
        status, output = self.recover("not-an-owner")
        self.assertEqual(status, 1, output)
        self.assertIn("has the PID or identity not-an-owner; nothing was changed", output)

    def test_a_guard_whose_owners_are_not_entries_in_admissions_format_is_left_alone_as_admission_refuses_it(self):
        # Recovery listed such a guard's entries one by one, an unreadable one beside a dead one that admission
        # never saw, or read some guards admission raised at as in its format (#72). It leaves each alone, as
        # admission refuses it, whether it lists entries or is named one by identity or PID.
        identity = self.stranded([{"command": "a", "argv": ["true"]}, {"command": "a", "settled": True}])
        written, entry = self.guard.read_text(), self.owners()[identity]
        record = resources.record_path(self.guard, identity)
        recorded = record.read_bytes()
        # The positive control: the guard as admission wrote it lists its dead entry, and, below, recovers it.
        status, output = self.recover()
        self.assertEqual(status, 0, output)
        self.assertIn(f"  {identity} stranded: PID {entry['pid']}, admitted ", output)
        for name, text in malformed_guards(identity, entry).items():
            self.guard.write_text(text)
            for owner in [[], [identity], [str(entry["pid"])]]:
                with self.subTest(name, owner=owner):
                    status, output = self.recover(*owner)
                    self.assertEqual(status, 1, output)
                    self.assertEqual(output, f"{self.guard} is unreadable or not in admission's format. Recovery leaves "
                                             "it alone; inspect it by hand.\n")
                    self.assertEqual(self.guard.read_text(), text)
                    self.assertEqual(record.read_bytes() if record.exists() else None, recorded)
        # The control's recovery, of the guard and record as admission wrote them, whatever a case changed.
        self.guard.write_text(written)
        record.write_bytes(recorded)
        status, output = self.recover(str(entry["pid"]))
        self.assertEqual(status, 0, output)
        self.assertIn("Recovered stranded", output)
        self.assertFalse(self.guard.exists())


class ReclamationTests(AdmissionCase):
    """A holder admission cannot confirm running, its PID gone, reused or its start unreadable, loses its slot at the
    next attempt: what is left of it is stopped, by PID and start only, its entry and slot freed, and the next waiter
    admitted (the owner's decision, 2026-11-13, vocaro/queuekeeper#23). On 2026-11-12 a ps census that failed left two
    holders whose PIDs were gone holding slots 3 and 4 while a gate and two lanes waited. Every signal goes through a
    recorder that passes on only those the test expects, to processes the test started, in a private namespace."""

    @property
    def guard(self):
        return Path(os.environ["QUEUEKEEPER_GATE_LOCK_FILE"] + ".warm-push-guard")

    def owners(self):
        return json.loads(self.guard.read_text())["owners"] if self.guard.exists() else {}

    def lines(self, event="reclaimed"):
        entries, _unreadable = resources.read_log()
        return [entry for entry in entries if entry["event"] == event]

    def sleeper(self, child=False):
        """A process this test started, sleeping, reaped as soon as it ends: its PID and start, and, with child, those
        of a child it started below it."""
        code = ("import subprocess, sys, time\n"
                + ("child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
                   "print(child.pid, flush=True)\n" if child else "print(0, flush=True)\n") + "time.sleep(120)\n")
        process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        below = int(process.stdout.readline())
        threading.Thread(target=process.wait, daemon=True).start()
        found = [(process.pid, resources.process_start(process.pid))]
        if child: found.append((below, resources.process_start(below)))
        for pid, start in found:
            self.addCleanup(lambda pid=pid, start=start: resources.process_start(pid) == start
                            and os.kill(pid, signal.SIGKILL))
        self.addCleanup(process.stdout.close)
        return found

    def ended_process(self):
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        start = resources.process_start(process.pid)
        process.kill()
        process.wait()
        return process.pid, start

    def hold(self, pid, start, slot=0, record=None, **fields):
        """A guard entry for pid and start, its slot file naming it, and its process record: its identity."""
        identity = uuid.uuid4().hex
        owners = self.owners()
        owners[identity] = {"pid": pid, "start": start, "label": f"holder {pid}", "exclusive": False, "model": False,
                            "admitted": "2026-11-12T17:44:00+00:00", **fields}
        resources.publish_guard(self.guard, {"vocaroEngineering": 1, "owners": owners})
        directory = resources.slot_directory()
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"slot{slot}").write_text(f"{pid} {identity} holder {pid}\n")
        if record is not None:
            resources.record_path(self.guard, identity).write_text("".join(json.dumps(line) + "\n" for line in record))
        return identity

    @contextlib.contextmanager
    def signals(self, allowed=()):
        """Record every signal but the existence check, and pass on only those to the PIDs allowed."""
        real, sent = os.kill, []
        def kill(pid, number):
            if number == 0: return real(pid, number)
            sent.append((pid, signal.Signals(number).name))
            if pid in allowed: return real(pid, number)
        # The recorder also intercepts Popen.terminate(). Keep the next waiter's idle sleep
        # helper out of this fixture so every signal still belongs to reclamation.
        with patch.object(resources.Admission, "_prevent_idle_sleep"), patch.object(resources.os, "kill", side_effect=kill):
            yield sent

    def failing(self, pids, error):
        """subprocess.run, but `ps -p` of one of pids raises error, as a ps that fails or times out does."""
        real = subprocess.run
        def run(command, *args, **kwargs):
            if command[:2] == ["ps", "-p"] and set(command[2].split(",")) & {str(pid) for pid in pids}: raise error
            return real(command, *args, **kwargs)
        return patch.object(resources.subprocess, "run", side_effect=run)

    def admitted_next(self, slot=0):
        """The next waiter's admission, which must take the freed slot."""
        with contextlib.redirect_stderr(StringIO()) as error, resources.Admission("next", timeout=0) as admitted:
            self.assertEqual([taken for taken, _fd in admitted.descriptors], [slot])
            self.assertIn(admitted.identity, self.owners())
        return admitted, error.getvalue()

    def test_a_holder_whose_pid_is_gone_is_freed_and_what_is_left_of_it_stopped(self):
        os.environ.update(HEAVY_SLOTS="1", HEAVY_SLOTS_MAX="1")
        pid, start = self.ended_process()
        (left, left_start), (below, below_start) = self.sleeper(child=True)
        mine = resources.process_start(os.getpid())
        # Its record names a process still running as itself, with a child below it, and this process and its parent,
        # which are never signaled.
        identity = self.hold(pid, start, record=[{"command": "a", "argv": ["swift", "test"]},
                                                 {"command": "a", "root": left, "processes": [[left, left_start]]},
                                                 {"command": "b", "processes": [[os.getpid(), mine]]}])
        with self.signals(allowed={left, below}) as sent:
            admitted, said = self.admitted_next()
        self.assertEqual(sorted(sent), sorted([(left, "SIGTERM"), (below, "SIGTERM")]))
        self.assertNotEqual(resources.process_start(left), left_start)
        self.assertNotEqual(resources.process_start(below), below_start)
        self.assertNotIn(identity, self.owners())
        self.assertFalse(resources.record_path(self.guard, identity).exists())
        (line,) = self.lines()
        self.assertEqual((line["identity"], line["pid"], line["process"], line["why"], line["slots"], line["model"]),
                         (identity, pid, "ended", f"its PID {pid} is gone", [0], False))
        self.assertEqual(sorted((item["pid"], tuple(item["signals"])) for item in line["signaled"]),
                         sorted([(left, ("SIGTERM",)), (below, ("SIGTERM",))]))
        self.assertEqual((line["survived"], line["replaced"], line["by"]["identity"]), ([], [], admitted.identity))
        self.assertIn(f"heavy: reclaimed holder {pid} (PID {pid}), slot 0: its process has ended (its PID {pid} is gone); "
                      f"signaled PID ", said)
        (logged,) = [entry for entry in self.lines("admitted") if entry["identity"] == admitted.identity]
        self.assertEqual(logged["reclaimed"], [identity])

    def test_a_root_the_record_names_before_its_start_is_stopped_when_born_before_the_records_last_write(self):
        # The owner was killed between starting its command and the first line that gives the command's start: the
        # record names only its root. On 2026-11-17 ExampleProject's warm-push test killed its keeper there, and admission
        # replaced slot0 while the lane ran on (vocaro/queuekeeper#176).
        os.environ.update(HEAVY_SLOTS="1", HEAVY_SLOTS_MAX="1")
        pid, start = self.ended_process()
        (root, root_start), (below, below_start) = self.sleeper(child=True)
        record = [{"command": "a", "argv": ["swift", "test"]}, {"command": "a", "root": root, "spaces": [root]}]
        identity = self.hold(pid, start, record=record)
        with self.signals(allowed={root, below}) as sent:
            self.admitted_next()
        self.assertEqual(sorted(sent), sorted([(root, "SIGTERM"), (below, "SIGTERM")]))
        self.assertNotEqual(resources.process_start(root), root_start)
        self.assertNotEqual(resources.process_start(below), below_start)
        self.assertNotIn(identity, self.owners())
        (line,) = self.lines()
        self.assertEqual(sorted(item["pid"] for item in line["signaled"]), sorted([root, below]))

    def test_a_root_born_after_the_records_last_write_is_another_process_and_never_signaled(self):
        # Its PID went to another process once the owner had ended, after the record's last write.
        os.environ.update(HEAVY_SLOTS="1", HEAVY_SLOTS_MAX="1")
        pid, start = self.ended_process()
        ((other, other_start),) = self.sleeper()
        identity = self.hold(pid, start, record=[{"command": "a", "argv": ["swift", "test"]},
                                                 {"command": "a", "root": other, "spaces": [other]}])
        written = processes.birth_time(other_start) - 2
        os.utime(resources.record_path(self.guard, identity), (written, written))
        with self.signals() as sent:
            self.admitted_next()
        self.assertEqual(sent, [])
        self.assertEqual(resources.process_start(other), other_start)
        self.assertNotIn(identity, self.owners())
        (line,) = self.lines()
        self.assertEqual(line["signaled"], [])

    def test_a_reused_pid_is_freed_and_never_signaled(self):
        os.environ.update(HEAVY_SLOTS="1", HEAVY_SLOTS_MAX="1")
        ((other, other_start),) = self.sleeper()
        # Another process now has the holder's PID, and a process its record names: neither start matches.
        identity = self.hold(other, "Thu Jan  1 00:00:00 1970",
                             record=[{"command": "a", "processes": [[other, "Fri Jan  2 00:00:00 1970"]]}])
        with self.signals() as sent:
            self.admitted_next()
        self.assertEqual(sent, [])
        self.assertEqual(resources.process_start(other), other_start)
        self.assertNotIn(identity, self.owners())
        (line,) = self.lines()
        self.assertEqual((line["process"], line["signaled"]), ("ended", []))
        self.assertIn(f"its PID {other} runs another process, started {' '.join(other_start.split())}", line["why"])

    def test_a_ps_census_that_fails_or_times_out_frees_what_the_kernel_reads_as_ended_and_keeps_a_live_holder(self):
        if sys.platform != "darwin": self.skipTest("the kernel's record of a process is read on macOS")
        os.environ.update(HEAVY_SLOTS="2", HEAVY_SLOTS_MAX="2")
        for error in [subprocess.TimeoutExpired(["ps"], resources.ENDED_PS_SECONDS), OSError("ps could not start")]:
            with self.subTest(type(error).__name__):
                self.guard.unlink(missing_ok=True)
                resources.log_path().unlink(missing_ok=True)
                ((live, live_start),), ((other, _other_start),) = self.sleeper(), self.sleeper()
                kept = self.hold(live, live_start, slot=1)
                # The live holder's lock, which it holds as long as it runs.
                _slot, held = resources.take_slot(resources.slot_directory(), 2, start=1)
                reused = self.hold(other, "Thu Jan  1 00:00:00 1970")
                try:
                    with self.failing([live, other], error), self.signals() as sent:
                        self.admitted_next(slot=0)
                finally:
                    os.close(held)
                self.assertEqual(sent, [])
                self.assertEqual(set(self.owners()), {kept})
                (line,) = self.lines()
                self.assertEqual((line["identity"], line["process"]), (reused, "ended"))
                self.assertIn("runs another process", line["why"])

    def test_a_holder_whose_start_cannot_be_read_is_freed_and_nothing_of_it_is_signaled(self):
        os.environ.update(HEAVY_SLOTS="1", HEAVY_SLOTS_MAX="1")
        (pid, start), (below, below_start) = self.sleeper(child=True)
        identity = self.hold(pid, start, record=[{"command": "a", "processes": [[pid, start], [below, below_start]]}])
        # Something still holds its slot's lock, as the holder would if it runs: the lock is replaced.
        _slot, held = resources.take_slot(resources.slot_directory(), 1)
        self.addCleanup(os.close, held)
        real = resources.kernel_start
        def kernel(asked):
            if asked == pid: raise OSError("sysctl KERN_PROC_PID: the kernel would not say")
            return real(asked)
        with self.failing([pid], subprocess.TimeoutExpired(["ps"], resources.ENDED_PS_SECONDS)), \
                patch.object(resources, "kernel_start", side_effect=kernel), self.signals() as sent:
            _admitted, said = self.admitted_next()
        # Its PID is not proven its own, so neither it nor its child is signaled.
        self.assertEqual(sent, [])
        self.assertEqual((resources.process_start(pid), resources.process_start(below)), (start, below_start))
        self.assertNotIn(identity, self.owners())
        (line,) = self.lines()
        self.assertEqual((line["process"], line["signaled"], line["replaced"]), ("unknown", [], ["slot0"]))
        self.assertIn(f"ps took more than {resources.ENDED_PS_SECONDS}s", line["why"])
        self.assertIn("neither it nor anything under it was signaled", line["unsignaled"])
        self.assertIn("its process could not be checked", said)

    def test_a_live_confirmed_holder_keeps_its_slot(self):
        # The control: a holder whose PID runs with its recorded start is never freed or signaled.
        os.environ.update(HEAVY_SLOTS="1", HEAVY_SLOTS_MAX="1")
        ((pid, start),) = self.sleeper()
        identity = self.hold(pid, start)
        _slot, held = resources.take_slot(resources.slot_directory(), 1)
        self.addCleanup(os.close, held)
        with self.signals() as sent, contextlib.redirect_stderr(StringIO()), self.assertRaises(TimeoutError):
            with resources.Admission("next", timeout=0): self.fail("admitted")
        self.assertEqual(sent, [])
        self.assertEqual(list(self.owners()), [identity])
        self.assertEqual(resources.process_start(pid), start)
        self.assertEqual(self.lines(), [])

    def test_stop_holder_signals_only_what_runs_as_itself_and_never_this_process_or_its_ancestors(self):
        # With a fake process table: the owner runs as itself, a child below it, this process, its parent and a
        # process whose PID was reused since the record named it.
        me, parent = os.getpid(), os.getppid()
        table = {5001: (1, 5001, "Thu Nov 12 17:00:00 2026"), 5002: (5001, 5001, "Thu Nov 12 17:00:01 2026"),
                 5003: (1, 5003, "Thu Nov 12 18:00:00 2026"), me: (parent, me, "now"), parent: (1, parent, "then")}
        gone = set()
        def kill(pid, number):
            if number == signal.SIGTERM: gone.add(pid)
        def start_of(pid):
            return None if pid in gone else table[pid][2] if pid in table else None
        identity = uuid.uuid4().hex
        resources.record_path(self.guard, identity).parent.mkdir(parents=True, exist_ok=True)
        resources.record_path(self.guard, identity).write_text("".join(json.dumps(line) + "\n" for line in [
            {"command": "a", "processes": [[5003, "Wed Nov 11 09:00:00 2026"], [me, "now"], [parent, "then"]]}]))
        entry = {"pid": 5001, "start": "Thu Nov 12 17:00:00 2026"}
        stopped = resources.stop_holder(self.guard, identity, entry, "ended", listing=lambda: table, start_of=start_of,
                                        kill=kill, clock=time.monotonic, sleep=lambda _seconds: None)
        self.assertEqual([(item["pid"], item["signals"]) for item in stopped["signaled"]],
                         [(5001, ["SIGTERM"]), (5002, ["SIGTERM"])])
        self.assertEqual(stopped["survived"], [])
        # What survives SIGTERM gets SIGKILL after the bound; one that survives that is named.
        gone.clear()
        stubborn = []
        with patch.object(resources, "RECLAIM_TERM_SECONDS", 0), patch.object(resources, "RECLAIM_KILL_SECONDS", 0):
            stopped = resources.stop_holder(self.guard, identity, entry, "ended", listing=lambda: table,
                                            start_of=lambda pid: table[pid][2] if pid in table else None,
                                            kill=lambda pid, number: stubborn.append((pid, number)), sleep=lambda _s: None)
        self.assertEqual(stubborn, [(5001, signal.SIGTERM), (5002, signal.SIGTERM),
                                    (5001, signal.SIGKILL), (5002, signal.SIGKILL)])
        self.assertEqual(stopped["survived"], [5001, 5002])
        # An unknown holder is signaled nothing.
        self.assertEqual(resources.stop_holder(self.guard, identity, entry, "unknown", listing=lambda: table,
                                               start_of=start_of, kill=lambda *_: self.fail("signaled"))["signaled"], [])
