"""Crash, ownership and reattachment tests for the host's provider-neutral journal."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from unittest.mock import patch

import host_isolation
from queuekeeper import environment_attempts as attempts, offload_host as host, processes, remote, resources
from test_support.environments import AdmissionMac, Provider, VM

HERE = {"name": "here", "ssh": None, "id": "AAAA-1"}


class Crash(BaseException):
    pass


class LifecycleProvider(Provider):
    def __init__(self):
        super().__init__()
        self.resource = None
        self.events = []
        self.crash = None
        self.quiescent = True
        self.identity = "object-incarnation-1"

    def step(self, operation, timeout):
        assert 0 < timeout <= 86400
        self.events.append(operation)
        if self.crash == operation: raise Crash(operation)

    def create(self, attempt, *, timeout):
        self.resource = dict(name=attempt["name"], marker=attempt["marker"], identity=self.identity, state="stopped")
        self.step("create", timeout)
        return self.identity

    def observe(self, attempt, *, timeout):
        self.step("observe", timeout)
        absent = {"state": "absent", **{key: attempt[key] for key in ("identity", "name", "marker")}}
        return dict(self.resource or absent, quiescent=self.quiescent)

    def run(self, attempt, *, timeout):
        self.compare(attempt)
        self.resource["state"] = "running"
        self.step("run", timeout)
        return {"exitCode": 0, "secret": "not a public result"}

    def compare(self, attempt):
        if not self.resource or any(self.resource[key] != attempt[key] for key in ("identity", "marker", "name")):
            raise ValueError("incarnation changed")

    def collect(self, attempt, *, timeout):
        self.compare(attempt)
        self.step("collect", timeout)
        return {"complete": True, "artifact": "private-log"}

    def dispose(self, attempt, *, timeout):
        self.compare(attempt)
        self.resource = None
        self.step("dispose", timeout)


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
                transition = self.registry._transition
                def failing(previous, state, detail, **fields):
                    record = transition(previous, state, detail, **fields)
                    if state == phase or phase == "identity" and fields.get("identity"): raise Crash(phase)
                    return record
                if phase != "reserved":
                    with patch.object(self.registry, "_transition", side_effect=failing), self.assertRaises(Crash):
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
        transition = self.registry._transition
        def crash_on_commit(previous, state, detail, **fields):
            record = transition(previous, state, detail, **fields)
            if state == "quarantined" or detail == "recovery acquired ownership": raise Crash(detail)
            return record
        with patch.object(self.registry, "_transition", side_effect=crash_on_commit):
            with self.assertRaises(Crash): attempt.abandon()
            self.assertEqual(self.registry.attempt(attempt.record["id"])["state"], "quarantined")
            with self.assertRaises(Crash): self.recover(attempt)
        self.assertEqual(self.recover(attempt)["state"], "released")
        self.assertEqual(host.environment_slots(6), set())
