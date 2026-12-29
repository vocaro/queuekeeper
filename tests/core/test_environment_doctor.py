"""Isolation doctor uses placement and the host journal without touching real environments."""
import contextlib
import io
import json
import os
import time
from unittest.mock import patch

import host_isolation
from queuekeeper import cli, environment_doctor as doctor, farm, offload_host as host, remote, resources
from test_support.environments import AdmissionMac, Crash, LifecycleProvider, VM, DEFINITION, FREE, HERE, PEER, lane, reading


class Provider(LifecycleProvider):
    def probe(self, record, *, timeout):
        self.compare(record)
        self.step("probe", timeout)
        return {"identity": record["identity"], "runnerIdentity": record["marker"], "contract": record["contract"],
                "toolVersion": "tart-2.0", "standardUser": True, "noHostShares": True, "networkEnforced": True,
                "privacyVerified": True, "desktopVerified": True, "captureVerified": True, "credential": "secret"}


class Doctor(AdmissionMac):
    def setUp(self):
        super().setUp()
        self.provider = self.registry.adapter = Provider()
        self.enterContext(patch.object(farm, "read", return_value=[PEER]))
        self.enterContext(patch.object(farm, "environment_parent", return_value=HERE))

    def item(self):
        return self.registry.find(self.registry.read(), VM)

    def test_check_only_reads_remote_and_local_without_mutation(self):
        before = {p.name: p.read_bytes() for p in self.here.iterdir()}
        peer = reading(PEER)
        peer["environments"]["registrations"][0]["contract"]["gui"] = False
        with patch.object(host, "capacity", wraps=host.capacity) as local, \
                patch.object(remote, "capacity_there", return_value=peer) as worker, \
                patch.object(self.provider, "inspect", side_effect=AssertionError("active provider call")):
            rows = doctor.inspect_lanes({"lanes": lane(), "queue": {"lanes": ["run"]}})
        self.assertEqual(rows[0]["state"], "eligible")
        self.assertTrue(local.call_args.kwargs["diagnostic"])
        self.assertTrue(worker.call_args.kwargs["diagnostic"])
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.here.iterdir()})
        with patch.object(cli, "load_plugins", side_effect=AssertionError("project code")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["doctor", "--isolation", "--host", "here", "--profile", VM[1], "--check-only", "--json"]), 0)
        self.assertNotIn("private-identity", output.getvalue())
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.here.iterdir()})

    def test_placement_severity_and_states(self):
        config = {"lanes": lane(), "queue": {"lanes": ["run"]}}
        cases = ((FREE, reading(PEER), "eligible", "info"), (FREE, FREE, "unavailable", "error"),
                 (FREE, "offline", "waiting", "warning"), (FREE, reading(PEER, busy=[0, 1, 2, 3]), "waiting", "info"))
        for local, worker, state, severity in cases:
            with self.subTest(state=state, severity=severity), patch.object(host, "capacity", return_value=local), \
                    patch.object(remote, "capacity_there", return_value=worker):
                row = doctor.inspect_lanes(config)[0]
                self.assertEqual((row["state"], row["severity"]), (state, severity))
                if severity == "error":
                    self.assertEqual(doctor.inspect_lanes({"lanes": lane()})[0]["severity"], "info")
        with patch.object(farm, "read", return_value=[dict(PEER, state=farm.PAUSED)]), \
                patch.object(host, "capacity", return_value=FREE):
            self.assertIn("paused", doctor.inspect_lanes(config)[0]["reason"])

    def test_probe_admission_and_teardown_and_expiry(self):
        original = dict(self.provider.original)
        ok, _, attempt_id = doctor.probe(self.registry, self.item(), admission_timeout=0)
        self.assertTrue(ok)
        attempt = self.registry.attempt(attempt_id)
        self.assertEqual(attempt["state"], "released")
        self.assertIsNone(attempt["result"])
        self.assertIsNone(self.provider.resource)
        self.assertEqual(self.provider.original, original)
        details = host.environment_doctor_inventory(self.registry.read())[0]
        self.assertEqual(details["probe"]["state"], "verified")
        self.assertNotIn("credential", json.dumps(details))
        expired = host.environment_doctor_inventory(self.registry.read(), at=time.time() + 86401)[0]
        self.assertEqual(expired["probe"]["state"], "stale")
        self.assertEqual(host.environment_slots(6), set())
        with patch.object(self.provider, "probe", side_effect=doctor.ProbeRefusal("pending-approval")):
            self.assertFalse(doctor.probe(self.registry, self.item(), admission_timeout=0)[0])
        self.assertEqual(self.provider.original, original)
        self.assertIsNone(self.provider.resource)
        self.assertIn("approval", host.environment_doctor_inventory(self.registry.read())[0]["probe"]["reason"])

    def test_recent_provider_refusals_and_disk_budget_are_diagnostic(self):
        config = {"lanes": lane(), "queue": {"lanes": ["run"]}}
        for reason, words in (("missing-tool", "tool is missing"), ("stale-helper", "helper is incompatible"),
                              ("image-drift", "baseline identity"), ("pending-approval", "approval")):
            with self.subTest(reason=reason):
                doctor.record_probe(self.registry, self.item(), reason)
                local = reading(HERE, environmentDoctor=host.environment_doctor_inventory(self.registry.read()))
                local["environmentPlacement"]["diskFreeGiB"] = 10
                with patch.object(host, "capacity", return_value=local), patch.object(remote, "capacity_there", return_value=reading(PEER)):
                    row = doctor.inspect_lanes(config)[0]
                self.assertEqual(row["severity"], "warning")
                found = next(mac for mac in row["hosts"] if mac["host"] == "here")
                self.assertEqual(found["state"], "busy")
                self.assertIn("disk space", found["reason"])
                self.assertIn(words, found["details"]["probe"]["reason"])
                self.assertEqual(found["verification"], "failed")
        older = reading(PEER)
        older.pop("environmentPlacement")
        with patch.object(host, "capacity", return_value=FREE), patch.object(remote, "capacity_there", return_value=older):
            row = doctor.inspect_lanes(config)[0]
            self.assertIn("placement protocol", row["reason"])
            self.assertEqual(row["severity"], "error")

    def test_new_supervisor_during_repair_refuses_the_stale_snapshot(self):
        claim = resources.EnvironmentClaim(self.registry, self.first, parent_id=self.registry.parent)
        with resources.Admission("abandoned", environment=claim, timeout=0):
            attempt = claim.attempt
            attempt.prepare(10)
            claim.token = None
        takeover = self.registry.recover_owner
        def race(snapshot, owner):
            takeover(snapshot, host.environment_supervisor())
            return takeover(snapshot, owner)
        with patch.object(host, "supervisor_alive", return_value=False), \
                patch.object(self.registry, "recover_owner", side_effect=race):
            with self.assertRaisesRegex(ValueError, "stale environment attempt owner"):
                doctor.repair(self.registry, self.item())
        self.assertNotIn("dispose", self.provider.events)
        self.assertEqual(self.registry.attempt(attempt.record["id"])["state"], "ready")
        with patch.object(host, "supervisor_alive", return_value=False):
            self.assertTrue(doctor.repair(self.registry, self.item())[0])

    def killed(self):
        """An attempt left ready, as by a run killed before its teardown."""
        claim = resources.EnvironmentClaim(self.registry, self.first, parent_id=self.registry.parent)
        with resources.Admission("killed", environment=claim, timeout=0):
            claim.attempt.prepare(10)
            claim.token = None
        return claim.attempt.record["id"]

    def waiting(self, tried, hosts=(None,)):
        """What a waiting run's recovery on this Mac returns and says, with the provider the registry fixture holds."""
        said = []
        with patch("queuekeeper.isolated_execution.provider_for", return_value=self.provider):
            return doctor.recover_waiting(hosts, tried, tell=said.append), said

    def test_waiting_run_retires_a_killed_runs_attempt_and_no_other(self):
        identifier = self.killed()
        for liveness in (True, None):
            with self.subTest(liveness=liveness), patch.object(host, "supervisor_alive", return_value=liveness):
                self.assertEqual(self.waiting(set()), (False, []))
        with patch.object(host, "supervisor_alive", return_value=False):
            self.assertEqual(self.waiting(set(), hosts=("elsewhere",)), (False, []))
            self.assertNotIn("dispose", self.provider.events)
            freed, said = self.waiting(set())
        self.assertTrue(freed)
        self.assertIn(f"retired VM attempt {identifier} on here", said[0])
        ended = self.registry.attempt(identifier)
        self.assertEqual((ended["state"], ended["result"], ended["absenceConfirmed"]), ("released", None, True))
        self.assertEqual(self.item()["leases"], {})

    def test_waiting_run_tries_once_and_leaves_an_unconfirmed_attempt_to_the_owner(self):
        identifier, tried = self.killed(), set()
        self.provider.quiescent = False
        with patch.object(host, "supervisor_alive", return_value=False):
            freed, said = self.waiting(tried)
            self.assertFalse(freed)
            self.assertIn("--repair`", said[0])
            self.assertEqual(self.registry.attempt(identifier)["state"], "quarantined")
            self.provider.quiescent = True
            self.assertEqual(self.waiting(tried), (False, []))
            # Another run leaves it too: whoever gave it up may still be at work on it.
            self.assertEqual(self.waiting(set()), (False, []))
            with self.assertRaisesRegex(ValueError, "repair it explicitly"):
                doctor.recover_dead(self.registry, identifier)
            self.assertTrue(doctor.repair(self.registry, self.item())[0])

    def test_waiting_run_asks_the_other_mac_to_retire_that_attempt_alone(self):
        dead = {"id": "a" * 32, "ownerState": "abandoned", "ownerPid": 7}
        live = {"id": "b" * 32, "ownerState": "active", "ownerPid": 8}
        there = {"environmentDoctor": [{"provider": VM[0], "profile": VM[1], "attempts": [dead, live]}]}
        said = []
        with patch.object(remote, "capacity_there", return_value=there), \
                patch.object(remote, "toolkit_qk", return_value=0) as asked:
            self.assertTrue(doctor.recover_waiting([PEER["ssh"]], set(), tell=said.append))
        asked.assert_called_once()
        self.assertEqual(asked.call_args.args[0], PEER["ssh"])
        words = asked.call_args.args[1]
        self.assertEqual(words[-3:], ["--repair", "--attempt", dead["id"]])
        self.assertEqual(words[words.index("--parent-id") + 1], PEER["id"])
        with patch.object(remote, "capacity_there", side_effect=remote.Unavailable("no answer")):
            self.assertFalse(doctor.recover_waiting([PEER["ssh"]], set(), tell=said.append))
        self.assertEqual(len(said), 1)

    def test_repair_of_one_attempt_leaves_the_baseline_unchecked(self):
        identifier = self.killed()
        words = ["doctor", "--isolation", "--host", "here", "--profile", VM[1], "--repair", "--attempt"]
        with patch.object(host, "supervisor_alive", return_value=False), \
                patch("queuekeeper.isolated_execution.provider_for", return_value=self.provider), \
                patch.object(doctor, "repair_baseline", side_effect=AssertionError("baseline")), \
                patch.object(self.provider, "inspect", side_effect=AssertionError("baseline")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main([*words, "c" * 32]), 1)
            self.assertIn("no such environment attempt", output.getvalue())
            self.assertEqual(cli.main([*words, identifier]), 0)
        self.assertEqual(self.registry.attempt(identifier)["state"], "released")

    def test_repair_refuses_live_or_unknown_then_recovers_without_verdict(self):
        claim = resources.EnvironmentClaim(self.registry, self.first, parent_id=self.registry.parent)
        with resources.Admission("abandoned", environment=claim, timeout=0):
            attempt = claim.attempt
            attempt.prepare(10)
            claim.token = None
        for liveness in (True, None):
            with patch.object(host, "supervisor_alive", return_value=liveness):
                with self.assertRaisesRegex(ValueError, "still live"):
                    doctor.repair(self.registry, self.item())
        with patch.object(host, "supervisor_alive", return_value=False):
            details = host.environment_doctor_inventory(self.registry.read())
            local = reading(HERE, environmentDoctor=details)
            with patch.object(host, "capacity", return_value=local), patch.object(remote, "capacity_there", return_value=FREE):
                rows = doctor.inspect_lanes({"lanes": lane(), "queue": {"lanes": ["run"]}})
            findings = doctor.attempt_findings(rows)
            self.assertEqual(findings[0]["attempt"], attempt.record["id"])
            self.assertEqual(findings[0]["remedy"], rows[0]["hosts"][-1]["nextCommand"])
            self.provider.quiescent = False
            with self.assertRaisesRegex(ValueError, "quarantined"):
                doctor.repair(self.registry, self.item())
            self.provider.quiescent = True
            self.assertTrue(doctor.repair(self.registry, self.item())[0])
            self.assertTrue(doctor.repair(self.registry, self.item())[0])
        self.assertIsNone(self.registry.attempt(attempt.record["id"])["result"])
        self.assertEqual(host.environment_slots(6), set())

    def test_authorized_managed_replacement_retries_same_nonce_and_keeps_original(self):
        self.registry.change("remove", *VM)
        self.provider.original["ownership"] = "managed"
        self.registry.change("add", *VM, dict(DEFINITION, ownership="managed"))
        old = self.item()
        self.provider.original["id"] = "drift"
        nonces = []
        self.provider.replacement_recipe = lambda item: "a" * 64
        inspect = self.provider.inspect
        def stage(item, *, recipe, nonce, timeout):
            nonces.append(nonce)
            if len(nonces) == 1: raise RuntimeError("interrupted staging")
            return {"id": "new-id", "source": "new-source", "contract": item["contract"], "verified": True}
        self.provider.stage_replacement = stage
        self.provider.inspect = lambda provider, source: ({"id": "new-id", "ownership": "managed", "stopped": True}
                            if source == "new-source" else inspect(provider, source))
        self.assertFalse(doctor.repair(self.registry, old)[0])
        self.assertEqual(self.item()["baselineId"], old["baselineId"])
        self.assertTrue(self.item().get("doctorReplacement"))
        self.assertEqual(host.environment_placement(self.registry.read())["vmInUse"], 1)
        with self.assertRaisesRegex(ValueError, "pending doctor repair"):
            self.registry.change("remove", *VM)
        self.assertTrue(doctor.repair(self.registry, self.item())[0])
        self.assertEqual(nonces[0], nonces[1])
        self.assertNotEqual(self.item()["revision"], old["revision"])
        self.assertEqual(self.item()["baselineId"], "new-id")
        self.assertEqual(host.environment_placement(self.registry.read())["vmInUse"], 0)
        self.assertEqual(self.provider.original["id"], "drift")
        self.assertTrue(doctor.repair(self.registry, self.item())[0])
        self.assertEqual(len(nonces), 2)

    def drifted_managed_baseline(self):
        self.registry.change("remove", *VM)
        self.provider.original["ownership"] = "managed"
        self.registry.change("add", *VM, dict(DEFINITION, ownership="managed"))
        self.provider.original["id"] = "drift"
        self.provider.replacement_recipe = lambda item: "a" * 64

    def owners(self):
        """The entries of the private Mac's real admission guard."""
        guard = resources.guard_path(os.environ)
        return list(json.loads(guard.read_text())["owners"].values()) if guard.exists() else []

    def test_refused_replacements_release_their_slots(self):
        self.enterContext(patch.object(doctor, "ADMISSION_TIMEOUT", 0))
        self.drifted_managed_baseline()
        staged = []
        def stage(item, *, recipe, nonce, timeout):
            staged.append(self.owners())
            raise RuntimeError("interrupted staging")
        self.provider.stage_replacement = stage
        self.assertFalse(doctor.repair_baseline(self.registry, self.item(), timeout=10)[0])
        self.assertEqual(len(staged[0]), 1)  # the admission is real, and was held during staging
        self.assertEqual(self.owners(), [])
        with self.registry._changing() as data:
            self.registry.find(data, VM)["doctorReplacement"]["owner"] = host.environment_supervisor()
        item = self.item()
        cases = (("different recipe", item, patch.object(self.provider, "replacement_recipe", lambda item: "b" * 64)),
                 ("generation or leases changed", dict(item, revision=item["revision"] - 1), contextlib.nullcontext()),
                 ("still live", item, contextlib.nullcontext()),
                 ("no resource budget", item, patch.object(host, "environment_placement", return_value={
                     "version": host.ENVIRONMENT_PLACEMENT_VERSION, "profiles": {}})))
        # Together the refusals ask for more slots than the guard has, so one kept entry starves a later one.
        for turn in range(2):
            for reason, asked, state in cases:
                with self.subTest(reason=reason, turn=turn), \
                        patch.object(host, "supervisor_alive", return_value=reason == "still live"), state:
                    with self.assertRaisesRegex(ValueError, reason):
                        doctor.repair_baseline(self.registry, asked, timeout=10)
                    self.assertEqual(self.owners(), [])
        self.assertEqual(len(staged), 1)
        with resources.Admission("later work", whole_host=True, timeout=0):
            self.assertEqual(len(self.owners()), 1)

    def test_an_unknown_end_of_staging_keeps_its_admission_for_inspection(self):
        self.enterContext(patch.object(doctor, "ADMISSION_TIMEOUT", 0))
        self.drifted_managed_baseline()
        def stage(item, *, recipe, nonce, timeout): raise Crash("staging")
        self.provider.stage_replacement = stage
        with self.assertRaises(Crash):
            doctor.repair_baseline(self.registry, self.item(), timeout=10)
        self.assertEqual([owner.get("uncertain") for owner in self.owners()], [True])
        self.assertIsNotNone(self.item()["doctorReplacement"]["owner"])

    def test_replacement_fence_refuses_changed_authority_and_stays_fenced(self):
        self.drifted_managed_baseline()
        inspect = self.provider.inspect
        self.provider.inspect = lambda provider, source: ({"id": "new-id", "ownership": "managed", "stopped": True}
                            if source == "new-source" else inspect(provider, source))
        during = []
        def stage(item, *, recipe, nonce, timeout):
            if during: during.pop()()
            else: raise RuntimeError("interrupted staging")
            return {"id": "new-id", "source": "new-source", "contract": item["contract"], "verified": True}
        self.provider.stage_replacement = stage
        self.assertFalse(doctor.repair(self.registry, self.item())[0])
        fence = self.item()["doctorReplacement"]
        self.assertIsNone(fence["owner"])
        journal = self.registry.path.read_bytes()
        self.provider.replacement_recipe = lambda item: "b" * 64
        with self.assertRaisesRegex(ValueError, "different recipe or resource budget"):
            doctor.repair_baseline(self.registry, self.item(), timeout=10)
        self.provider.replacement_recipe = lambda item: "a" * 64
        stale = dict(self.item(), revision=self.item()["revision"] - 1)
        with self.assertRaisesRegex(ValueError, "generation or leases changed"):
            doctor.repair_baseline(self.registry, stale, timeout=10)
        self.assertEqual(self.registry.path.read_bytes(), journal)
        with self.registry._changing() as data:
            self.registry.find(data, VM)["doctorReplacement"]["owner"] = host.environment_supervisor()
        with patch.object(host, "supervisor_alive", return_value=None):
            with self.assertRaisesRegex(ValueError, "still live"):
                doctor.repair_baseline(self.registry, self.item(), timeout=10)
        def overtaken():
            with self.registry._changing() as data:
                self.registry.find(data, VM)["revision"] = data["revision"]
        during.append(overtaken)
        with patch.object(host, "supervisor_alive", return_value=False):
            self.assertFalse(doctor.repair_baseline(self.registry, self.item(), timeout=10)[0])
        found = self.item()
        self.assertEqual((found["source"], found["doctorReplacement"]["nonce"], found["doctorReplacement"]["owner"]),
                         (DEFINITION["source"], fence["nonce"], None))
        self.assertEqual(host.environment_placement(self.registry.read())["vmInUse"], 1)
