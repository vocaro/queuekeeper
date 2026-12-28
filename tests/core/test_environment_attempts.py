"""Crash, ownership and reattachment tests for the host's provider-neutral journal."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from unittest.mock import patch

import host_isolation
from queuekeeper import cli, environment_attempts as attempts, offload_host as host, processes, remote, resources
from test_support.environments import COST, AdmissionMac, Crash, LifecycleProvider, VM

HERE = {"name": "here", "ssh": None, "id": "AAAA-1"}


class Journal(AdmissionMac):
    # Reuse the synthetic host and resource budget.
    def setUp(self):
        super().setUp()
        self.provider = self.registry.adapter = LifecycleProvider()

    def open(self, dispatch="dispatch-original", *, model=False):
        claim = resources.EnvironmentClaim(self.registry, self.first, parent_id=self.registry.parent, dispatch=dispatch)
        with resources.Admission("guest", environment=claim, timeout=0, model=model):
            # A synthetic process death leaves the journal intact and no slot locks. Test the journal
            # independently of the dying process's normal context-manager exit.
            attempt = claim.attempt
            claim.token = None
        return attempt

    def recover(self, attempt):
        with patch.object(host, "supervisor_alive", return_value=False):
            return attempts.recover(self.registry, attempt.record["id"])

    def test_normal_release_and_remote_replay(self):
        claim = resources.EnvironmentClaim(self.registry, self.first, parent_id=self.registry.parent, dispatch="normal")
        with resources.Admission("guest", environment=claim, timeout=0):
            attempt = claim.attempt
            attempt.prepare(60)
            attempt.run(60)
            self.assertIsNone(remote.environment_attempt(HERE, "normal")["result"])
            with patch.dict(os.environ):
                os.environ.pop(resources.TOKEN)
                with self.assertRaises(host.ExistingAttempt):
                    with resources.Admission("duplicate", environment=resources.EnvironmentClaim(
                            self.registry, self.first, parent_id=self.registry.parent, dispatch="normal"), timeout=0): pass
            attempt.dispose(60)
            claim.confirm_end()
        record = remote.environment_attempt(HERE, "normal")
        self.assertEqual(record["result"], {"exitCode": 0})
        self.assertNotIn("marker", record)
        self.assertNotIn("private-log", json.dumps(record))
        self.assertEqual(record, remote.environment_attempt(HERE, record["id"]))
        with self.assertRaises(host.ExistingAttempt) as error:
            with resources.Admission("replay", environment=resources.EnvironmentClaim(
                    self.registry, self.first, parent_id=self.registry.parent, dispatch="normal"), timeout=0): pass
        self.assertEqual(error.exception.attempt, record)
        self.assertEqual(self.provider.events.count("create"), 1)

    def test_farm_survey_retains_the_journal_charge_without_provider_calls(self):
        attempt = self.open()
        record = attempt.record
        before = list(self.provider.events)
        inventory = host.environment_view(time.time(), 4)
        self.assertEqual(self.provider.events, before)
        self.assertEqual(inventory["reservedSlots"], record["slots"])
        public = inventory["attempts"][0]
        self.assertEqual((public["id"], public["admission"], public["state"]), (record["id"], record["admission"], "reserved"))
        for key in ("source", "baselineId", "lease", "marker", "owner", "identity", "evidence"):
            self.assertNotIn(key, public)
        self.recover(attempt)
        released = host.environment_view(time.time(), 4)
        self.assertEqual(released["reservedSlots"], [])
        self.assertEqual(released["attempts"][0]["state"], "released")

    def test_crash_at_each_provider_call(self):
        for n, operation in enumerate(("create", "observe", "run", "collect", "dispose")):
            with self.subTest(operation=operation):
                attempt = self.open(f"crash-{n}")
                self.provider.crash = operation
                try:
                    attempt.prepare(60)
                    attempt.run(60)
                    attempt.dispose(60)
                    self.fail("expected simulated death")
                except Crash: pass
                self.provider.crash = None
                self.assertIsNone(self.registry.attempt(attempt.record["id"])["result"])
                self.assertEqual(host.environment_slots(6), {0, 1})
                ended = self.recover(attempt)
                self.assertEqual(ended["state"], "released")
                self.assertIsNone(ended["result"])
                self.assertIsNone(self.provider.resource)
                self.assertEqual(self.recover(attempt), ended)
                self.assertEqual(host.environment_slots(6), set())

    def test_crash_at_each_journal_transition(self):
        for n, phase in enumerate(("reserved", "preparing", "identity", "ready", "running", "collecting", "disposing", "released")):
            with self.subTest(phase=phase):
                attempt = self.open(f"journal-{n}")
                transition = self.registry.transition_attempt
                def failing(previous, state, detail, **fields):
                    record = transition(previous, state, detail, **fields)
                    if state == phase or phase == "identity" and fields.get("identity"): raise Crash(phase)
                    return record
                if phase != "reserved":
                    with patch.object(self.registry, "transition_attempt", side_effect=failing), self.assertRaises(Crash):
                        attempt.prepare(60)
                        attempt.run(60)
                        attempt.dispose(60)
                ended = self.recover(attempt)
                self.assertEqual(ended["state"], "released")
                self.assertEqual(ended["result"], {"exitCode": 0} if phase == "released" else None)
                self.assertIsNone(self.provider.resource)

    def test_no_name_only_or_reused_identity_cleanup_and_delayed_old_owner(self):
        attempt = self.open()
        attempt.prepare(60)
        original = dict(self.provider.resource)
        for key, value in (("marker", "other"), ("identity", "reused-uid"), ("name", "renamed")):
            self.provider.resource = dict(original, **{key: value})
            with self.assertRaises(processes.Unconfirmed): self.recover(attempt)
            self.assertEqual(self.provider.resource[key], value)
            self.assertEqual(self.registry.attempt(attempt.record["id"])["state"], "quarantined")
            self.assertEqual(host.environment_slots(6), {0, 1})
        self.provider.resource = original
        ended = self.recover(attempt)
        self.assertEqual(ended["state"], "released")
        newer = self.open("newer")
        newer.prepare(60)
        with self.assertRaisesRegex(ValueError, "stale"):
            attempt.dispose(60)
        self.assertEqual(self.provider.resource["marker"], newer.record["marker"])
        self.recover(newer)

    def test_two_recoverers_and_active_or_unknown_owner(self):
        attempt = self.open()
        attempt.prepare(60)
        for live in (True, None):
            with patch.object(host, "supervisor_alive", return_value=live):
                with self.assertRaisesRegex(ValueError, "still live"):
                    attempts.recover(self.registry, attempt.record["id"])
        barrier = threading.Barrier(2)
        def takeover():
            snapshot = self.registry.attempt(attempt.record["id"])
            barrier.wait(timeout=5)
            try: return self.registry.recover_owner(snapshot, host.environment_supervisor())
            except ValueError: return None
        with patch.object(host, "supervisor_alive", return_value=False), ThreadPoolExecutor(max_workers=2) as pool:
            winners = [record for record in pool.map(lambda _: takeover(), range(2)) if record is not None]
        self.assertEqual(len(winners), 1)
        attempts.Attempt(self.registry, winners[0]).dispose(60, abandoned=True)
        self.assertEqual(self.provider.events.count("dispose"), 1)

    def test_reboot_pid_reuse_and_unreadable_process(self):
        owner = {"pid": 123, "boot": "boot", "start": "1.000000"}
        with patch.object(host, "output", return_value="new-boot"):
            self.assertIs(host.supervisor_alive(owner), False)
        with patch.object(host, "output", return_value="boot"):
            with patch.object(host, "kernel_start", return_value="1.000001"):
                self.assertIs(host.supervisor_alive(owner), False)
            with patch.object(host, "kernel_start", side_effect=OSError):
                self.assertIsNone(host.supervisor_alive(owner))

    def test_uncertain_creation_charged_until_provider_fences_it_and_doctor_recovers(self):
        attempt = self.open()
        attempt.begin()
        self.provider.quiescent = False
        with self.assertRaises(processes.Unconfirmed): self.recover(attempt)
        with self.assertRaises(TimeoutError):
            with resources.Admission("whole host", whole_host=True, timeout=0): pass
        with resources.Admission("ordinary", timeout=0) as active:
            self.assertEqual(active.descriptors[0][0], 2)
        self.assertEqual(host.environment_placement(self.registry.read())["vmInUse"], 1)
        with self.assertRaisesRegex(ValueError, "journaled lease"):
            self.registry.finish(attempt.record["lease"], confirmed=True)
        self.assertTrue(attempts.doctor(self.registry))
        self.provider.quiescent = True
        self.assertEqual(attempts.doctor(self.registry, repair=True), [])
        self.assertEqual(host.environment_placement(self.registry.read())["vmInUse"], 0)
        self.assertEqual(self.registry.attempt(attempt.record["id"])["state"], "released")

    def test_generation_pause_and_late_cleanup_cannot_touch_replacement(self):
        attempt = self.open()
        attempt.prepare(60)
        self.registry.change("pause", *VM)
        self.registry.change("resume", *VM)
        self.assertNotEqual(self.registry.find(self.registry.read(), VM)["revision"], attempt.record["profileRevision"])
        with self.assertRaisesRegex(ValueError, "active"):
            self.registry.change("remove", *VM)
        original = dict(self.provider.resource)
        dispose = self.provider.dispose
        def replaced(record, *, timeout):
            self.provider.resource["marker"] = "replaced-between-observe-and-dispose"
            return dispose(record, timeout=timeout)
        with patch.object(self.provider, "dispose", side_effect=replaced), self.assertRaises(processes.Unconfirmed):
            self.recover(attempt)
        self.assertEqual(self.provider.resource["marker"], "replaced-between-observe-and-dispose")
        self.provider.resource = original
        self.recover(attempt)
        self.registry.change("remove", *VM)
        self.assertEqual(self.registry.attempt(attempt.record["id"])["state"], "released")

    def test_unreadable_journal_on_opted_in_host_keeps_slots_held(self):
        attempt = self.open()
        before = self.registry.path.read_text()
        self.registry.path.write_text("broken")
        self.assertEqual(host.environment_slots(6), set(range(6)))
        self.registry.path.write_text(before)
        self.assertEqual(host.environment_slots(6), {0, 1})
        self.recover(attempt)

    def test_timed_out_or_cancelled_provider_never_publishes_pass(self):
        for n, failure in enumerate((TimeoutError("create timed out"), processes.Interrupted(15, "creation cancelled"))):
            attempt = self.open(f"timeout-{n}")
            create = self.provider.create
            def interrupted(record, *, timeout):
                create(record, timeout=timeout)
                raise failure
            with patch.object(self.provider, "create", side_effect=interrupted), self.assertRaises(type(failure)):
                attempt.prepare(30)
            self.assertEqual(self.registry.attempt(attempt.record["id"])["state"], "quarantined")
            self.assertIsNone(self.recover(attempt)["result"])

    def test_cancelled_export_keeps_charge_until_recovery_and_never_publishes_pass(self):
        attempt = self.open("interrupted-export")
        attempt.prepare(60)
        attempt.run(60)
        with patch.object(self.provider, "collect", side_effect=processes.Interrupted(15, "export cancelled")), \
                self.assertRaises(processes.Unconfirmed):
            attempt.dispose(60)
        stopped = self.registry.attempt(attempt.record["id"])
        self.assertEqual(stopped["state"], "quarantined")
        self.assertIsNone(stopped["result"])
        self.assertEqual(host.environment_slots(6), {0, 1})
        self.assertIsNotNone(self.provider.resource)
        ended = self.recover(attempt)
        self.assertEqual(ended["state"], "released")
        self.assertTrue(ended["absenceConfirmed"])
        self.assertIsNone(ended["result"])
        self.assertIsNone(self.provider.resource)
        self.assertEqual(host.environment_slots(6), set())
        self.assertEqual(self.recover(attempt), ended)
        self.assertEqual(self.provider.events.count("dispose"), 1)

    def test_abandoned_model_charge_and_unused_recovery_without_provider(self):
        attempt = self.open(model=True)
        self.assertEqual(host.environment_reservations(6), ({0, 1}, True))
        with self.assertRaises(TimeoutError):
            with resources.Admission("model", model=True, timeout=0): pass
        registry = host.EnvironmentRegistry()
        with patch.object(host, "supervisor_alive", return_value=False):
            self.assertTrue(attempts.doctor(registry))
            self.assertEqual(attempts.doctor(registry, repair=True), [])
        self.assertEqual(host.environment_reservations(6), (set(), False))
        self.assertEqual(registry.attempt(attempt.record["id"])["state"], "released")

    def test_name_only_absence_cannot_publish_pass_or_release(self):
        attempt = self.open()
        attempt.prepare(60)
        attempt.run(60)
        observe = self.provider.observe
        def name_only(record, *, timeout):
            if self.provider.resource is None:
                return {"state": "absent", "name": record["name"], "quiescent": True}
            return observe(record, timeout=timeout)
        with patch.object(self.provider, "observe", side_effect=name_only), self.assertRaises(processes.Unconfirmed):
            attempt.dispose(60)
        self.assertIsNone(self.registry.attempt(attempt.record["id"])["result"])
        self.assertEqual(host.environment_slots(6), {0, 1})
        self.assertIsNone(self.recover(attempt)["result"])

    def test_interrupted_quarantine_and_recovery_ownership_transfer_are_recoverable(self):
        attempt = self.open()
        attempt.begin()
        transition = self.registry.transition_attempt
        def crash_on_commit(previous, state, detail, **fields):
            record = transition(previous, state, detail, **fields)
            if state == "quarantined" or detail == "recovery acquired ownership": raise Crash(detail)
            return record
        with patch.object(self.registry, "transition_attempt", side_effect=crash_on_commit):
            with self.assertRaises(Crash): attempt.abandon()
            self.assertEqual(self.registry.attempt(attempt.record["id"])["state"], "quarantined")
            with self.assertRaises(Crash): self.recover(attempt)
        self.assertEqual(self.recover(attempt)["state"], "released")
        self.assertEqual(host.environment_slots(6), set())


class RefusedForRecords(AdmissionMac):
    """A request refused only for slots, or the model, that the environment journal counts as held (#691)."""
    RECOVER = "qk farm vm setup books-ui-v1 --host here --recover-setup --plan"

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(host, "mac_name", return_value="Mac-A"))
        self.alive = self.enterContext(patch.object(host, "supervisor_alive", return_value=False))
        # Every record here is counted for slots and the model that no process holds.
        self.path = self.here / host.ENVIRONMENTS

    def setup_record(self, slots=6, model=True):
        host.BaselineJournal(self.registry).reserve(
            "qk-base-books", "books-ui-v1", self.first["revision"], cost=COST, slots=slots, model=model,
            storage="/private/fixture", network="none", image="synthetic", recipe="synthetic")

    def guest(self):
        claim = resources.EnvironmentClaim(self.registry, self.first, parent_id=self.registry.parent, dispatch="guest")
        with resources.Admission("guest", environment=claim, timeout=0, exclusive=True):
            claim.token = None
        return claim.attempt_id

    def refused(self, **options):
        """What a request refused at once is told, and its withdrawn line."""
        with patch.dict(os.environ):
            os.environ.pop(resources.TOKEN, None)
            with self.assertRaises(TimeoutError) as raised:
                with resources.Admission("asked", timeout=0, **options): self.fail("admitted")
        line = json.loads((self.here / resources.LOG).read_text().splitlines()[-1])
        self.assertEqual((line["event"], line["outcome"]), ("withdrawn", "timed-out"))
        return str(raised.exception), line

    def test_a_dead_setups_record_is_named_with_its_recovery_command(self):
        self.setup_record()
        for options in ({}, {"exclusive": True}, {"whole_host": True}, {"width": 3}):
            with self.subTest(**options):
                said, line = self.refused(**options)
                self.assertIn("; baseline setup (books-ui-v1) retains its host reservation; its supervisor is gone: "
                              f"run `{self.RECOVER}` on Mac-A; waited 0s", said)
                self.assertTrue(said.startswith("Resource queue busy on Mac-A: "), said)
                self.assertEqual(line["environmentRecords"], [
                    {"record": "baselineSetup", "name": "qk-base-books", "profile": "books-ui-v1",
                     "slots": list(range(6)), "model": True, "supervisor": "gone", "recovery": self.RECOVER}])
                self.assertEqual((line["wait"]["blockers"], line["wait"]["refusals"]),
                                 ({"environmentRecord": 1}, {"model" if "exclusive" in options else "slots": 1}))
        # The doctor gives the same words and command.
        self.assertEqual(attempts.doctor(self.registry),
                         [f"baseline setup (books-ui-v1) retains its host reservation; {self.RECOVER}"])

    def test_the_session_on_the_mac_that_sent_the_work_is_shown_the_record_and_command(self):
        self.setup_record()
        said, _line = self.refused()
        declined = self.base / "declined.json"
        with patch.dict(os.environ, {host.DECLINED: str(declined)}): cli.record_admission_decline(said)
        shown = host.declined_reason(declined)
        self.assertIn("baseline setup (books-ui-v1)", shown)
        self.assertIn(f"run `{self.RECOVER}` on Mac-A", shown)

    def test_a_running_or_unknown_supervisor_is_named_without_the_command(self):
        self.setup_record()
        for alive, words, state in ((True, "its supervisor still runs", "running"),
                                    (None, "whether its supervisor still runs is unknown", "unknown")):
            with self.subTest(state):
                self.alive.return_value = alive
                said, line = self.refused()
                self.assertIn(f"baseline setup (books-ui-v1) retains its host reservation; {words}; waited", said)
                self.assertNotIn("recover-setup", said + json.dumps(line))
                self.assertEqual(line["environmentRecords"][0]["supervisor"], state)
                self.assertEqual(line["wait"]["blockers"], {"environmentRecord": 1})

    def test_an_unreleased_guest_attempt_is_named_and_its_command_given_only_once_its_supervisor_is_gone(self):
        self.alive.return_value = True
        identifier = self.guest()
        words = f"environment attempt {identifier} (books-ui-v1) is reserved; its reservation remains charged; "
        said, line = self.refused()
        self.assertIn(words + "its supervisor still runs; waited", said)
        self.assertNotIn("--repair", said + json.dumps(line))
        self.assertEqual([(record["record"], record["name"], record["supervisor"]) for record in line["environmentRecords"]],
                         [("attempt", identifier, "running")])
        self.assertEqual(line["wait"]["blockers"], {"environmentRecord": 1})
        self.alive.return_value = False
        said, line = self.refused()
        command = "qk doctor --isolation --host here --provider tart --profile books-ui-v1 --repair"
        self.assertIn(words + f"its supervisor is gone: run `{command}` on Mac-A", said)
        self.assertEqual(line["environmentRecords"][0]["recovery"], command)

    def test_a_journal_that_cannot_be_read_is_named_and_not_busy_slots(self):
        self.setup_record()
        for why, change in (("cannot read environments.json on this Mac", lambda: self.path.write_text("{")),
                            ("it is missing", self.path.unlink)):
            change()
            for options, kind in (({}, "slots"), ({"whole_host": True}, "slots"), ({"model": True}, "model")):
                with self.subTest(why, **options):
                    said, line = self.refused(**options)
                    self.assertIn(f"Resource queue busy on Mac-A: the environment journal of Mac-A, environments.json, cannot "
                                  f"be read ({why}), so every slot and the model are counted as held; `qk doctor` on Mac-A "
                                  "checks it; waited", said)
                    self.assertNotRegex(said, "(is|are) busy")
                    self.assertEqual(line["environmentRecords"],
                                     [{"record": "journal", "name": "environments.json", "why": why}])
                    self.assertEqual((line["wait"]["blockers"], line["wait"]["refusals"]),
                                     ({"environmentRecord": 1}, {kind: 1}))

    def test_the_model_counted_for_a_record_names_it(self):
        self.setup_record(slots=1)
        said, line = self.refused(model=True)
        self.assertIn("the on-device model, one run at a time, is counted as held; baseline setup (books-ui-v1)", said)
        self.assertEqual((line["wait"]["blockers"], line["wait"]["refusals"]), ({"environmentRecord": 1}, {"model": 1}))

    def test_slots_that_running_work_holds_are_not_laid_to_a_record(self):
        # The record's one slot is beyond the guaranteed ones, which work holds, and the CPU withholds the rest.
        self.setup_record(slots=1, model=False)
        data = json.loads(self.path.read_text())
        data["baselineSetups"]["qk-base-books"]["slots"] = [5]
        self.path.write_text(json.dumps(data))
        for slot in range(4):
            _slot, fd = resources.take_slot(self.here, slot + 1, start=slot)
            self.addCleanup(os.close, fd)
        with patch.object(resources, "cpu_busy", return_value=(99.0, 15.0)), patch.dict(os.environ, {"HEAVY_BUSY_LIMIT": "40"}):
            for options in ({}, {"whole_host": True}):
                with self.subTest(**options):
                    said, line = self.refused(**options)
                    self.assertNotIn("baseline setup", said)
                    self.assertNotIn("environmentRecords", line)
                    self.assertNotIn("environmentRecord", line["wait"]["blockers"])
        # With the CPU quiet and slot 4 held too, only the record keeps a one-slot request from slot 5.
        _slot, fd = resources.take_slot(self.here, 5, start=4)
        self.addCleanup(os.close, fd)
        self.assertEqual(self.refused()[1]["wait"]["blockers"], {"environmentRecord": 1})

    def test_a_record_that_cannot_be_named_still_leaves_the_refusal(self):
        self.setup_record()
        with patch.object(host, "supervisor_alive", side_effect=RuntimeError("no reading")):
            said, line = self.refused()
        self.assertRegex(said, r"^Resource queue busy on Mac-A: all 4 guaranteed slots are busy .*nothing ran$")
        self.assertEqual((line["environmentRecords"], line["wait"]["blockers"]), ([{"error": "no reading"}], {"slots": 1}))

    def test_a_waiting_request_reads_the_supervisor_once_a_minute(self):
        self.setup_record()
        with self.assertRaises(TimeoutError):
            with resources.Admission("asked", timeout=0.2) as admission: self.fail(admission)
        self.assertEqual(self.alive.call_count, 1)
