"""Isolated placement uses only physical-host surveys and the parent's ordinary admission."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
import signal
import threading
import unittest
from unittest.mock import Mock, patch

import host_isolation
from queuekeeper import cli, config, environment_doctor, farm, isolation, isolation_receipts, merge_queue, offload_host as host, processes, remote, resources
from test_support.environments import AdmissionMac, BUDGET, VM, FREE, HERE, PEER, lane, reading


class Placement(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(farm, "read", return_value=[PEER]))
        self.enterContext(patch.object(host, "hardware_id", return_value=HERE["id"]))

    def place(self, lanes, here_reading, there_reading, **options):
        return remote.isolated_placement(lanes, "run", read_here=lambda: here_reading, read_there=lambda _: there_reading,
                                         **options)

    def test_a_vm_on_neither_either_and_both_parents_and_explicit_targets(self):
        local, other = reading(HERE), reading(PEER)
        for here, there, expected in ((FREE, FREE, []), (local, FREE, ["here"]),
                                      (FREE, other, ["worker"]), (local, other, ["worker", "here"])):
            with self.subTest(expected=expected):
                found = self.place(lane(), here, there)
                self.assertEqual([mac["name"] for _, _, mac, _ in found.ready], expected)
                self.assertEqual(found.status, 0 if expected else 78)
                self.assertEqual(self.place(lane(), here, there, hosts=()).status, 0 if "here" in expected else 78)
                self.assertEqual(self.place(lane(), here, there, target="worker", here=False).status,
                                 0 if "worker" in expected else 78)
        self.assertEqual(self.place(lane(here="owner"), FREE, other).status, 78)
        self.assertEqual(self.place(lane(), local, other, target="unregistered").status, 78)

    def test_mixed_gate_planner_and_doctor_agree_with_each_parent_combination(self):
        lanes = {"gate": {"command": ["test"]}, "install": {**lane()["run"], "isolation": {"kind": "clean-vm", "profile": "cli-v1"}},
                 "guest": lane()["run"]}
        project = config.parse(json.dumps({"schemaVersion": 1, "name": "pilot", "plugins": [],
                                           "lanes": lanes, "queue": {"lanes": list(lanes)}}))

        def combined(parent):
            vm = reading(parent)
            vm["environments"]["registrations"].append({**vm["environments"]["registrations"][0], "profile": "cli-v1"})
            return vm

        for local, peer, names in ((FREE, FREE, set()), (combined(HERE), FREE, {"here"}),
                                   (FREE, combined(PEER), {"worker"}),
                                   (combined(HERE), combined(PEER), {"here", "worker"})):
            with self.subTest(hosts=names), patch.object(host, "capacity", return_value=local), \
                    patch.object(remote, "capacity_there", return_value=peer):
                rows = environment_doctor.inspect_lanes(project)
                self.assertEqual({row["lane"] for row in rows}, {"install", "guest"})
                for row in rows:
                    found = remote.isolated_placement(lanes, row["lane"])
                    self.assertEqual({mac["name"] for _, _, mac, _ in found.ready}, names)
                    self.assertEqual({mac["host"] for mac in row["hosts"] if mac["state"] == "eligible"}, names)
                    self.assertEqual(found.status, 0 if names else 78)
                    self.assertEqual(row["severity"], "info" if names else "error")
                    self.assertTrue(row["required"])
        with patch.object(host, "capacity", return_value=FREE), \
                patch.object(remote, "capacity_there", return_value=FREE):
            native = {**project, "lanes": {"gate": lanes["gate"]}, "queue": {"lanes": ["gate"]}}
            self.assertEqual(environment_doctor.inspect_lanes(native), [])

    def test_project_placement_and_verification_mode_on_the_same_farm(self):
        local, other = reading(HERE), reading(PEER)
        fresh = other["environments"]["registrations"][0]
        fresh["contract"] = dict(fresh["contract"], mode=host.FRESH_MODE, gui=False)
        fresh["provisioningId"] = "c" * 64
        fresh["unknownGuestFacts"] = list(host.UNKNOWN_FRESH_FACTS)
        strict_lane = lane()
        fresh_lane = lane()
        fresh_lane["run"]["isolation"]["mode"] = host.FRESH_MODE
        self.assertEqual([mac["name"] for _, _, mac, _ in self.place(strict_lane, local, other).ready], ["here"])
        self.assertEqual([mac["name"] for _, _, mac, _ in self.place(fresh_lane, local, other).ready], ["worker"])
        self.assertEqual(self.place(strict_lane, local, other, vm_placement="remote").status, 78)
        self.assertEqual(self.place(fresh_lane, local, other, vm_placement="local").status, 78)
        self.assertEqual(self.place(fresh_lane, local, other, vm_placement="remote", hosts=()).status, 78)
        self.assertEqual(self.place(strict_lane, local, other, vm_placement="local", here=False, target="worker").status, 78)
        with patch.object(farm, "read", return_value=[]):
            self.assertEqual(self.place(strict_lane, local, FREE).status, 0)
        capped = {"lanes": strict_lane, "vmPolicy": {"placement": "local", "maxConcurrent": 1}}
        uncapped = {"lanes": strict_lane}
        with (patch.object(host, "capacity", return_value=local),
              patch.object(remote, "capacity_there", return_value=other),
              patch.object(isolation_receipts, "project_usage", return_value=1)):
            row, = environment_doctor.inspect_lanes(capped, root="fixture")
            self.assertEqual((row["state"], row["projectVmPending"]), ("waiting", 1))
            row, = environment_doctor.inspect_lanes(uncapped, root="different")
            self.assertEqual(row["state"], "eligible")

    def test_fresh_gui_registration_requires_both_independent_measurements(self):
        item = reading(HERE)["environments"]["registrations"][0]
        item["contract"] = dict(item["contract"], gui=True, mode=host.FRESH_MODE)
        for protocol in (None, "desktop-v1-books", "other"):
            if protocol:
                item["desktopProtocol"] = protocol
            else:
                item.pop("desktopProtocol", None)
            with self.assertRaisesRegex(ValueError, "preparation evidence"):
                host.environment_registration(item, 1, 0, 0)
        item["provisioningId"] = "c" * 64
        for protocol in (None, "other"):
            item["desktopProtocol"] = protocol
            with self.assertRaisesRegex(ValueError, "desktop evidence"):
                host.environment_registration(item, 1, 0, 0)
        for protocol in ("desktop-v1-books", "desktop-v1-ui", "desktop-v1-picker"):
            item["desktopProtocol"] = protocol
            registered = host.environment_registration(item, 1, 0, 0)
            self.assertEqual(registered["desktopProtocol"], protocol)
            self.assertEqual(registered["unknownGuestFacts"], list(host.UNKNOWN_FRESH_FACTS))

    def test_contract_generation_protocol_identity_and_parent_pause(self):
        local, other = reading(HERE), reading(PEER)
        item = other["environments"]["registrations"][0]
        item["contract"] = dict(item["contract"], version=2)
        found = self.place(lane(), local, other)
        self.assertEqual(found.status, 78)
        self.assertIn("conflicting verified environment contracts", found.words())
        item["contract"] = dict(item["contract"], version=1, runnerProtocol=2)
        self.assertIn("incompatible runner protocol", self.place(lane(), FREE, other).words())
        item["contract"]["runnerProtocol"] = 1
        item["revision"] = 2
        self.assertIn("invalid environment inventory", self.place(lane(), FREE, other).words())
        item["revision"] = 1
        other["environments"]["parentId"] = HERE["id"]
        self.assertIn("hardware UUID", self.place(lane(), FREE, other).words())
        with patch.object(farm, "read", return_value=[dict(PEER, state=farm.PAUSED)]):
            self.assertIn("paused", self.place(lane(), FREE, reading(PEER)).words())

    def test_guest_gui_never_needs_physical_foreground_or_screen(self):
        gui = lane(foreground=True, unlockedScreen=True, display=True)
        local = reading(HERE)
        self.assertEqual(self.place(gui, local, FREE, screen=True).status, 0)
        item = local["environments"]["registrations"][0]
        item["contract"]["gui"] = False
        self.assertIn("guest GUI", self.place(gui, local, FREE).words())
        self.assertIsNone(remote.spare(FREE, "here"))
        self.assertIn("foreground", remote.spare(FREE, "here", foreground=True))

    def test_host_rules_budget_and_headroom_are_combined(self):
        local, other = reading(HERE, cpuBusy=10), reading(PEER, cpuBusy=30)
        self.assertEqual(self.place(lane(), local, other).ready[0][2]["name"], "here")
        self.assertEqual(self.place(lane(labels=["license"]), local, other).status, 78)
        for key, value, words in (("vmInUse", 1, "VM limit"), ("memoryInUseGiB", 6, "memory budget"),
                                  ("diskFreeGiB", 15, "disk space"), ("memoryPressure", 2, "memory pressure")):
            with self.subTest(key=key):
                limited = reading(HERE)
                limited["environmentPlacement"][key] = value
                found = self.place(lane(), limited, FREE)
                self.assertEqual(found.status, 75)
                self.assertIn(words, found.words())
        found = self.place(lane(), reading(HERE, busy=[0, 1, 2]), FREE)
        self.assertEqual(found.status, 75)
        self.assertIn("2 slots wide", found.words())
        self.assertEqual(self.place(lane(wholeHost=True), reading(HERE, busy=[5]), FREE).status, 75)
        old = reading(HERE)
        del old["environmentPlacement"]
        self.assertIn("placement protocol", self.place(lane(), old, FREE).words())

    def test_a_waiting_lane_may_hold_a_place_only_where_the_macs_own_room_keeps_it_off(self):
        """vocaro/queuekeeper#736: the place records what the lane's own request on that Mac would."""
        gate = {"wholeHost": ["Another project's gate"], "busy": [0, 1, 2, 3]}
        for name, options, there, places in (
                ("as wide as the VM costs", {}, gate, {PEER["ssh"]: {"width": 2}}),
                ("whole Mac by the lane", {"wholeHost": True}, gate, {PEER["ssh"]: {"slotSource": "wholeHostLane"}}),
                ("whole Mac by the VM", {}, {**gate, "slots": 2, "slotsMax": 2, "busy": [0, 1]},
                 {PEER["ssh"]: {"slotSource": "environmentWidth", "askedWidth": 2}}),
                ("exclusive work, which would hold back everything", {"resource": "exclusive"}, gate, {}),
                ("a Mac about to restart", {}, {**gate, "maintenance": True}, {}),
                ("a Mac with room", {}, {}, {})):
            with self.subTest(name):
                self.assertEqual(self.place(lane(**options), FREE, reading(PEER, **there)).places, places)
        # Another VM runs there: slots kept for this one would stand idle until it ends.
        full = reading(PEER, **gate)
        full["environmentPlacement"] = {**full["environmentPlacement"], "vmInUse": 1}
        found = self.place(lane(), FREE, full)
        self.assertEqual((found.waiting, found.places), ([PEER["ssh"]], {}))
        single = reading(PEER, **gate)
        single["environmentPlacement"] = {**single["environmentPlacement"], "profiles": {
            key: {**cost, "slots": 1} for key, cost in single["environmentPlacement"]["profiles"].items()}}
        self.assertEqual(self.place(lane(), FREE, single).places, {PEER["ssh"]: {"ordinary": True}})

    def test_each_macs_reading_carries_the_lanes_arrival_and_place(self):
        def asked(host, request, **options):
            requests.append(request)
            return reading(PEER)
        requests, identity = [], "c" * 32
        with patch.object(remote, "ask", side_effect=asked), patch.object(host, "capacity", return_value=FREE) as here, \
                resources.request_order(remote.time.time() - 60, identity):
            remote.isolated_placement(lane(), "run")
        self.assertEqual(requests[0]["own"], identity)
        self.assertAlmostEqual(requests[0]["requestAge"], 60, delta=30)
        self.assertEqual(here.call_args.kwargs["own"], identity)

    def test_unreachable_host_is_reconsidered_and_no_losing_offer_is_allocated(self):
        gone = remote.Unreachable("worker: SSH host unreachable", "wake it")
        read = Mock(side_effect=[gone, reading(PEER)])
        def survey():
            return remote.isolated_placement(lane(), "run", here=False, read_there=read)
        with patch.object(remote.time, "sleep"):
            found = remote.wait_isolated(survey, 1, poll=0.01)
        self.assertEqual(found.status, 0)
        self.assertEqual(read.call_count, 2)
        with patch.object(remote, "capacity_there", side_effect=gone):
            found = remote.wait_isolated(lambda: remote.isolated_placement(lane(), "run", here=False), 0)
        self.assertEqual(found.status, 75)
        self.assertIn("SSH host unreachable", found.words())
        with patch.object(processes, "requested", return_value=signal.SIGTERM):
            with self.assertRaises(processes.Interrupted):
                remote.wait_isolated(survey, 1)
        send = Mock(side_effect=AssertionError("native dispatch"))
        offered = remote.Offer("run", "here", send, environment=lane()["run"]["isolation"])
        with contextlib.redirect_stderr(io.StringIO()): self.assertEqual(offered.make(), 78)
        send.assert_not_called()

    def test_early_run_and_doctor_use_the_same_placement_without_project_or_foreground_startup(self):
        config = {"schemaVersion": 1, "name": "placement", "lanes": lane(foreground=True)}
        local, other = reading(HERE), reading(PEER)
        with patch.object(remote.offload_host, "capacity", return_value=local), \
                patch.object(remote, "capacity_there", return_value=other), \
                patch.object(cli.isolation, "working_tree", return_value=config), \
                patch.object(cli.isolation, "operator", return_value={}), \
                patch.object(cli, "load_plugins", side_effect=AssertionError("project startup")), \
                patch.object(remote, "foreground_hosts", side_effect=AssertionError("physical desktop")), \
                contextlib.redirect_stderr(io.StringIO()) as said:
            result = cli.main(["run", "--here", "run"])
            self.assertEqual(result, 78)
            self.assertIn("here offers books-ui-v1", said.getvalue())
            self.assertNotIn("worker offers", said.getvalue())
            said.truncate(0)
            said.seek(0)
            self.assertEqual(cli.main(["remote", "run", "--host", "worker", "run"]), 78)
            self.assertIn("worker offers books-ui-v1", said.getvalue())
            self.assertNotIn("here offers", said.getvalue())
            self.assertIn("worker offers books-ui-v1", remote.unplaceable_lanes(config)[0])

    def test_queue_retry_and_stack_use_guest_placement_and_narrow_explicit_local_retry(self):
        lanes = lane(foreground=True)
        worker = Mock(local_retry_lane=None, unlocked=set(), protected={})
        runner = Mock(lane_now=("run", None, None))
        with patch.object(host, "capacity", return_value=FREE), \
                patch.object(remote, "capacity_there", return_value=reading(PEER)):
            self.assertEqual(merge_queue.Worker.retry_macs(worker, {"lanes": lanes}, runner)[0], [PEER["ssh"]])
            worker.local_retry_lane = "run"
            self.assertEqual(merge_queue.Worker.retry_macs(worker, {"lanes": lanes}, runner)[0], [])
            self.assertIsNone(merge_queue.Worker.stack_room(worker, [PEER["ssh"]], None, [], lanes, "run"))
            self.assertIn("no environment inventory", merge_queue.Worker.stack_room(
                worker, [PEER["ssh"]], None, ["--here"], lanes, "run"))

    def test_effective_operator_isolation_also_controls_retry_and_stack_placement(self):
        lanes = lane(foreground=True)
        request = isolation.requirement('run', lanes['run'].pop('isolation'))
        worker = Mock(local_retry_lane='run', unlocked=set(), required_isolation={'run': request}, protected={})
        runner = Mock(lane_now=('run', None, None), required_isolation={'run': request})
        with (patch.object(host, 'capacity', return_value=FREE),
              patch.object(remote, 'capacity_there', return_value=reading(PEER))):
            self.assertEqual(merge_queue.Worker.retry_macs(worker, {'lanes': lanes}, runner)[0], [])
            self.assertIn('no environment inventory', merge_queue.Worker.stack_room(
                worker, [PEER['ssh']], None, ['--here'], lanes, 'run'))
            self.assertIsNone(merge_queue.Worker.stack_room(worker, [PEER['ssh']], None, [], lanes, 'run'))


class ParentAdmission(AdmissionMac):
    def test_host_admission_counts_guest_width_and_blocks_whole_host_and_other_profiles(self):
        with resources.Admission("guest", environment=self.claim(self.first), timeout=0) as active:
            self.assertEqual([slot for slot, _ in active.descriptors], [0, 1])
            with patch.dict(os.environ):
                os.environ.pop(resources.TOKEN)
                with self.assertRaisesRegex(TimeoutError, "VM limit"):
                    with resources.Admission("two", timeout=0, environment=self.claim(self.second)): self.fail("admitted")
                with self.assertRaises(TimeoutError):
                    with resources.Admission("whole", whole_host=True, timeout=0): self.fail("admitted")
                with resources.Admission("native", timeout=0) as native:
                    self.assertEqual(native.descriptors[0][0], 2)
            self.assertEqual(len(self.registry.read()["registrations"][0]["leases"]), 1)
        with resources.Admission("next", environment=self.claim(self.second), timeout=0): pass
        self.assertTrue(all(not item["leases"] for item in self.registry.read()["registrations"]))
        self.provider.copy.verify.assert_not_called()
        self.assertEqual(self.provider.cleaned, [])

    def test_the_queue_says_which_run_waits_and_when_its_original_is_being_checked(self):
        """vocaro/queuekeeper#736: the check comes before any attempt is recorded."""
        inspect, seen = self.provider.inspect, []
        def checked(provider, source):
            seen.extend(host.admissions_now()["waiters"])
            return inspect(provider, source)
        with self.real_processes(), patch.object(self.provider, "inspect", side_effect=checked):
            claim = self.claim(self.first)
            with resources.Admission("guest", environment=claim, timeout=0):
                self.assertEqual([(row["environmentDispatch"], row.get("checking")) for row in seen], [(claim.dispatch, True)])
                self.assertEqual(seen[0]["environment"], {"provider": VM[0], "profile": VM[1]})
                self.assertEqual(host.admissions_now()["waiters"], [])
                waiting = self.claim(self.second)
                waited = resources.Admission("two", environment=waiting, timeout=0)
                with patch.dict(os.environ):
                    os.environ.pop(resources.TOKEN)
                    self.assertFalse(waited._attempt())
                [row] = host.admissions_now()["waiters"]
                self.assertEqual((row["environmentDispatch"], row.get("checking")), (waiting.dispatch, None))

    def test_recheck_stale_offer_and_new_budget_releases_partial_slots(self):
        with self.assertRaisesRegex(ValueError, "different physical Mac"):
            resources.EnvironmentClaim(self.registry, self.first, parent_id="former-mac")
        self.registry.change("pause", *VM)
        self.registry.change("resume", *VM)
        with self.assertRaisesRegex(ValueError, "stale"):
            with resources.Admission("stale", environment=self.claim(self.first), timeout=0): self.fail("admitted")
        item = self.registry.find(self.registry.summary(self.registry.read()), VM)
        with patch.object(host, "environment_space", return_value=(200, 15)):
            with self.assertRaisesRegex(TimeoutError, "disk space"):
                with resources.Admission("disk", environment=self.claim(item), timeout=0): self.fail("admitted")
        with resources.Admission("whole", whole_host=True, timeout=0): pass
        self.assertTrue(all(not item["leases"] for item in self.registry.read()["registrations"]))

    def test_native_whole_host_and_canceled_unstarted_offer_leave_no_lease(self):
        with resources.Admission("native gate", whole_host=True, timeout=0):
            with patch.dict(os.environ):
                os.environ.pop(resources.TOKEN)
                with self.assertRaises(TimeoutError):
                    with resources.Admission("guest", environment=self.claim(self.first), timeout=0): self.fail("admitted")
        with self.assertRaises(processes.Interrupted):
            with resources.Admission("canceled", environment=self.claim(self.first), timeout=0):
                raise processes.Interrupted(signal.SIGTERM, "before allocation")
        self.assertTrue(all(not item["leases"] for item in self.registry.read()["registrations"]))
        with resources.Admission("next", environment=self.claim(self.first), timeout=0): pass

    def test_opening_record_failure_rolls_back_the_environment_and_slots(self):
        with patch.object(resources.Admission, "_open_record", side_effect=OSError("interrupted record")):
            with self.assertRaisesRegex(OSError, "interrupted record"):
                with resources.Admission("guest", environment=self.claim(self.first), timeout=0): self.fail("admitted")
        self.assertTrue(all(not item["leases"] for item in self.registry.read()["registrations"]))
        with resources.Admission("whole", whole_host=True, timeout=0): pass

    def test_stop_after_a_successful_claim_releases_it_before_any_allocation(self):
        with patch.object(processes, "requested", return_value=signal.SIGTERM):
            with self.assertRaisesRegex(processes.Interrupted, "before environment allocation"):
                with resources.Admission("guest", environment=self.claim(self.first), timeout=0): self.fail("admitted")
        self.assertTrue(all(not item["leases"] for item in self.registry.read()["registrations"]))
        with resources.Admission("whole", whole_host=True, timeout=0): pass

    def test_busy_environment_attempt_retains_its_arrival_and_releases_partial_claims(self):
        with resources.Admission("guest", environment=self.claim(self.first), timeout=0):
            with patch.dict(os.environ):
                os.environ.pop(resources.TOKEN)
                place = resources.Place()
                try:
                    with self.assertRaisesRegex(TimeoutError, "VM limit"):
                        with resources.Admission("waiting guest", place=place, environment=self.claim(self.second),
                                                 timeout=0): self.fail("admitted")
                    queued = resources.queued_requests(resources.slot_directory() / resources.QUEUE)
                    self.assertEqual([(item["identity"], item["queuedAt"]) for item in queued],
                                     [(place.identity, place.started)])
                finally: place.leave()

    def test_two_receiving_claims_cannot_win_last_host_vm_slot(self):
        # Two contenders have physical CPU room. The registry serializes their final claims.
        barrier = threading.Barrier(2)
        def reserve(item):
            barrier.wait(timeout=10)
            try:
                return self.registry._reserve(item["provider"], item["profile"], item["revision"], item["contract"],
                                              admitted_width=2)
            except host.EnvironmentBusy: return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            tokens = list(pool.map(reserve, [self.first, self.second]))
        self.assertEqual(sum(token is not None for token in tokens), 1)
        self.registry.finish(next(token for token in tokens if token), confirmed=True)
        self.assertTrue(all(not item["leases"] for item in self.registry.read()["registrations"]))

    def test_uncertain_teardown_keeps_memory_and_disk_cost_even_if_policy_changes(self):
        claim = self.claim(self.first)
        with self.assertRaisesRegex(processes.Unconfirmed, "teardown is unconfirmed"):
            with resources.Admission("guest", environment=claim, timeout=0): claim.begin()
        updated = json.loads(self.policy.read_text())
        updated["profiles"]["tart:books-ui-v1"] = {"slots": 1, "memoryGiB": 1, "diskGiB": 1}
        self.policy.write_text(json.dumps(updated))
        budget = host.environment_placement(self.registry.read())
        self.assertEqual((budget["vmInUse"], budget["memoryInUseGiB"], budget["diskReservedGiB"]), (1, 4, 8))
        self.assertEqual(self.registry.summary(self.registry.read())["registrations"][0]["state"], "uncertain")
