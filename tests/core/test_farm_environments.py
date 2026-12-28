"""The Mac that owns the environment decides what can be registered, advertised and reserved."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
import json
import os
import subprocess
import sys
import threading
from unittest.mock import patch

import host_isolation
from queuekeeper import cli, farm, isolated_execution, offload_host as host, remote, resources


from test_support.environments import CONTRACT, DEFINITION, PrivateMac, Provider, VM


class Registry(PrivateMac):
    def add(self, **options):
        return self.registry.change("add", *VM, {**DEFINITION, **options})["registrations"][0]

    def state(self):
        return self.registry.summary(self.registry.read())["registrations"][0]

    def take(self, item):
        return self.registry.reserve(*VM, item["revision"], item["contract"])

    def test_verification_uses_only_the_copy_and_inventory_is_public_data(self):
        item = self.add()
        self.assertEqual(item["state"], "ready")
        self.assertIsNotNone(item["verifiedAt"])
        self.assertEqual(self.provider.cleaned, ["fresh-copy"])
        self.provider.copy.verify.assert_called_once_with()
        token = self.take(item)
        with patch.object(host, "identity", return_value={}), patch.object(host, "host_health"), \
                patch.object(host, "device_record"), patch.object(host, "python_crash_reports"):
            survey = host.answer({"toolchain": None})["environments"]
        self.assertEqual(survey, host.answer({"capacity": True})["environments"])
        self.assertEqual(survey["version"], 1)
        self.assertEqual(survey["parentId"], "AAAA-1")
        self.assertEqual(survey["registrations"][0]["inUse"], 1)
        for private in ("private-base", "private-identity", "credential", "fresh-copy", token):
            self.assertNotIn(private, json.dumps(survey))
        self.provider.copy.verify.assert_called_once_with()
        self.assertEqual(self.registry.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.registry.read()["registrations"][0]["baselineId"], "private-identity")

    def test_missing_running_wrong_owner_and_non_disposable_templates_are_never_verified(self):
        good = self.provider.original
        for original, error in ((None, "does not exist"), (dict(good, stopped=False), "stopped"),
                                (dict(good, ownership="managed"), "ownership")):
            self.provider.original = original
            with self.subTest(original=original), self.assertRaisesRegex(ValueError, error): self.add()
        self.provider.original = good
        self.provider.copy.identity = good["id"]
        with self.assertRaisesRegex(ValueError, "disposable"): self.add()
        self.provider.copy.verify.assert_not_called()
        self.assertFalse(self.registry.path.exists())

    def test_pending_is_unusable_until_verified_and_a_bad_check_cannot_leave_it_ready(self):
        pending = host.EnvironmentRegistry()
        declared = {**DEFINITION, "contract": dict(CONTRACT, os=None, toolchain=None)}
        pending.change("add", *VM, declared)
        item = self.state()
        self.assertEqual(item["state"], "pending")
        with self.assertRaisesRegex(ValueError, "pending"): self.take(item)
        self.registry.change("verify", *VM)
        verified = self.state()
        self.assertEqual(verified["contract"], CONTRACT)
        self.assertGreater(verified["revision"], item["revision"])
        self.provider.copy.verify.return_value = dict(CONTRACT, runnerProtocol=2)
        with self.assertRaisesRegex(ValueError, "contract"): self.registry.change("verify", *VM)
        self.assertEqual(self.state()["state"], "pending")
        self.assertEqual(self.provider.cleaned, ["fresh-copy"] * 2)

    def test_neither_a_stale_revision_nor_a_cached_ready_state_can_authorize_a_reservation(self):
        known = self.add()
        self.registry.change("pause", *VM)
        self.registry.change("resume", *VM)
        with self.assertRaisesRegex(ValueError, "stale"): self.take(known)
        with self.assertRaisesRegex(ValueError, "contract"): self.take(dict(self.state(), contract=dict(CONTRACT, gui=True)))
        self.provider.original["id"] = "replaced"
        with self.assertRaisesRegex(ValueError, "identity changed"): self.take(self.state())
        with self.assertRaisesRegex(ValueError, "unavailable"):
            host.EnvironmentRegistry().reserve(*VM, self.state()["revision"], CONTRACT)

    def test_pause_drains_and_uncertain_ownership_blocks_reuse_and_removal(self):
        item = self.add(capacity=2)
        first, second = self.take(item), self.take(item)
        with self.assertRaisesRegex(ValueError, "capacity"): self.take(item)
        self.registry.change("pause", *VM)
        self.assertEqual(self.state()["state"], "draining")
        with self.assertRaisesRegex(ValueError, "active"): self.registry.change("remove", *VM)
        self.registry.finish(first, confirmed=True)
        with self.assertRaisesRegex(ValueError, "paused"): self.take(self.state())
        self.registry.finish(second, confirmed=False)
        self.registry.change("resume", *VM)
        self.assertEqual(self.state()["state"], "uncertain")
        with self.assertRaisesRegex(ValueError, "uncertain"): self.take(self.state())
        with self.assertRaisesRegex(ValueError, "uncertain"): self.registry.change("remove", *VM)
        self.registry.finish(second, confirmed=True)
        self.registry.change("remove", *VM)
        self.assertEqual(self.registry.read()["registrations"], [])
        self.assertEqual(self.provider.original["id"], "private-identity")

    def test_two_profiles_are_kept_apart_and_neither_source_is_deleted(self):
        self.add()
        self.provider.original.update(ownership="managed", id="other-id")
        key = ("tart", "cli-v1")
        self.registry.change("add", *key, dict(DEFINITION, ownership="managed", source="private-other"))
        self.assertEqual(len(self.registry.read()["registrations"]), 2)
        token = self.registry.reserve(*key, 2, CONTRACT)
        self.registry.change("pause", *key)
        with self.assertRaisesRegex(ValueError, "active"): self.registry.change("remove", *key)
        self.registry.finish(token, confirmed=True)
        self.registry.change("remove", *key)
        self.assertEqual(self.provider.original["id"], "other-id")
        self.assertEqual(self.state()["profile"], VM[1])

    def test_concurrent_writers_preserve_other_profiles_and_only_one_wins_a_duplicate(self):
        start = threading.Barrier(6)
        def register(profile):
            start.wait(timeout=10)
            try: host.EnvironmentRegistry().change("add", "tart", profile, DEFINITION)
            except ValueError as error: return str(error)
        with ThreadPoolExecutor(max_workers=6) as pool:
            errors = list(pool.map(register, ["one", "two", "dup", "three", "dup", "four"]))
        self.assertEqual(sum(error is None for error in errors), 5)
        self.assertIn("already registered", next(error for error in errors if error))
        data = self.registry.read()
        self.assertEqual((len(data["registrations"]), data["revision"]), (5, 5))

    def test_two_concurrent_reservations_cannot_exceed_capacity(self):
        item = self.add()
        start = threading.Barrier(2)
        def take():
            start.wait(timeout=10)
            try: return self.take(item)
            except ValueError as error:
                self.assertIn("capacity", str(error))
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(take) for _ in range(2)]
            [token] = [result for future in futures if (result := future.result())]
        self.assertEqual(self.state()["state"], "full")
        self.registry.finish(token, confirmed=True)
        self.assertEqual(self.state()["state"], "ready")

    def test_a_shared_name_and_revision_cannot_make_two_sources_on_different_parents_identical(self):
        here = self.add()
        with patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(self.base / "other"), host.HARDWARE_VARIABLE: "BBBB-2"}):
            provider = Provider()
            provider.original["id"] = "other-baseline"
            registry = host.EnvironmentRegistry("BBBB-2", provider)
            there = registry.change("add", *VM, dict(DEFINITION, source="other-base"))["registrations"][0]
            self.assertEqual(here["contract"], there["contract"])
            self.assertNotEqual(self.registry.read()["registrations"][0]["baselineId"],
                                registry.read()["registrations"][0]["baselineId"])
            with self.assertRaisesRegex(ValueError, "UUID"): host.EnvironmentRegistry("AAAA-1", provider)

    def test_interrupted_writes_and_corrupt_state_never_erase_a_live_record(self):
        original = self.add()
        before = self.registry.path.read_bytes()
        with patch.object(host.os, "replace", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            self.take(original)
        self.assertEqual(self.registry.path.read_bytes(), before)
        self.assertFalse(list(self.here.glob(".environments.*")))
        data = self.registry.read()
        del data["registrations"][0]["leases"]
        for damaged in (json.dumps(data), "{"):
            self.registry.path.write_text(damaged)
            with self.assertRaises(ValueError): self.registry.change("remove", *VM)
            self.assertEqual(self.registry.path.read_text(), damaged)
            reading = host.capacity()
            self.assertIn("error", reading["environments"])
            self.assertNotIn("error", reading)


class Commands(PrivateMac):
    def setUp(self):
        super().setUp()
        self.there = self.base / "worker"
        self.remote_id = "BBBB-2"
        self.ask = self.enterContext(patch.object(remote, "ask", side_effect=self.answer))
        self.enterContext(patch.object(cli, "load_plugins", side_effect=AssertionError("project plugin startup")))

    def answer(self, ssh, request, **_):
        self.assertEqual(ssh, "worker.invalid")
        with patch.object(host, "admission_directory", return_value=self.there), \
                patch.object(host, "hardware_id", return_value=self.remote_id):
            return host.answer(request)

    def join(self):
        farm.add("worker.invalid", join=lambda _: {"id": self.remote_id, "name": "worker"})

    def qk(self, *words, status=0):
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as error:
            result = cli.main(["--project", str(self.base), "farm", *words])
        self.assertEqual(result, status, error.getvalue())
        return output.getvalue() or error.getvalue()

    def add(self, name, *options, status=0):
        return self.qk("vm", "add", VM[1], "--tart-template", "books-base", "--host", name, *options, status=status)

    def test_here_only_and_no_registrations_need_no_self_entry_or_provider(self):
        with patch.object(host.shutil, "which", side_effect=AssertionError("tool lookup")):
            self.assertEqual(json.loads(self.qk("vm", "list", "--json"))["hosts"][0]["registrations"], [])
            self.assertFalse(self.here.exists())
            self.assertIn("pending", self.add("here"))
            with patch.object(isolated_execution, "provider_for", side_effect=AssertionError("qualification requires explicit verify")):
                self.assertIn("pending", self.qk("vm", "add", "cli-v1", "--tart-template", "private", "--host", "here"))
            listed = json.loads(self.qk("vm", "list", "--json"))
            self.assertEqual({r["profile"] for r in listed["hosts"][0]["registrations"]}, {VM[1], "cli-v1"})
            self.assertNotIn("private", json.dumps(listed))
            self.assertIn("tart books-ui-v1", self.qk("list", "--environments"))
            self.assertEqual(json.loads(self.qk("list", "--json")), {"macs": [], "deviceRecord": None})
        self.ask.assert_not_called()
        self.assertFalse(farm.path().exists())

    def test_remote_parent_renames_and_pauses_keep_the_same_binding_and_the_original_inventory(self):
        self.join()
        original = self.qk("list", "--json")
        self.add("worker")
        self.assertTrue((self.there / host.ENVIRONMENTS).is_file())
        self.assertFalse(self.registry.path.exists())
        self.assertEqual(original, self.qk("list", "--json"))
        self.assertEqual(farm.destinations(), ("worker.invalid",))
        farm.rename("worker", "desk")
        self.assertIn("paused", self.qk("vm", "pause", VM[1], "--host", "desk"))
        self.assertIn("pending", self.qk("vm", "resume", VM[1], "--host", "desk"))
        self.assertIn("already registered", self.add("desk", status=2))
        farm.pause("desk")
        macs = json.loads(self.qk("list", "--environments", "--json"))["hosts"]
        self.assertEqual((macs[1]["parentId"], macs[1]["state"]), ("BBBB-2", "paused"))
        self.assertEqual(macs[0]["registrations"], [])
        self.assertEqual(macs[1]["registrations"][0]["revision"], 3)
        with patch.object(host, "admission_directory", return_value=self.there), \
                patch.object(host, "hardware_id", return_value=self.remote_id):
            receiver = host.EnvironmentRegistry(self.remote_id, self.provider)
            item = receiver.change("verify", *VM)["registrations"][0]
        def take(mac, *request):
            self.assertEqual(mac["id"], receiver.parent)
            return receiver.reserve(*request)
        with self.assertRaisesRegex(ValueError, "paused"):
            farm.reserve_environment("desk", self.remote_id, item, take=take)
        farm.resume("desk")
        with self.assertRaisesRegex(ValueError, "UUID"):
            farm.reserve_environment("desk", "former-mac", item, take=take)
        token = farm.reserve_environment("desk", self.remote_id, item, take=take)
        self.assertIn("draining", self.qk("vm", "pause", VM[1], "--host", "desk"))
        self.qk("vm", "remove", VM[1], "--host", "desk", status=2)
        receiver.finish(token, confirmed=True)
        self.assertIn("unregistered", self.qk("vm", "remove", VM[1], "--host", "desk"))
        self.assertEqual(json.loads((self.there / host.ENVIRONMENTS).read_text())["registrations"], [])

    def test_matching_contracts_on_different_macs_and_conflicts_in_a_combined_inventory(self):
        self.join()
        options = ["--os", "macos-15.4", "--toolchain", "xcode-16.3", "--gui", "--network", "none"]
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()) as refused:
            farm.main(["vm", "add", VM[1], "--tart-template", "books-base", "--host", "here", "--network", "outbound"])
        self.assertIn("invalid choice: 'outbound'", refused.getvalue())
        self.add("here", *options)
        self.add("worker", *options, "--capacity", "2")
        found = json.loads(self.qk("vm", "list", "--json"))
        self.assertEqual(found["problems"], [])
        self.assertEqual([mac["registrations"][0]["capacity"] for mac in found["hosts"]], [1, 2])
        self.qk("vm", "remove", VM[1], "--host", "worker")
        self.add("worker", *options, "--contract-version", "2")
        conflict = json.loads(self.qk("list", "--environments", "--json", status=2))
        self.assertIn("version is 1 on here and 2 on worker", conflict["problems"][0])

    def test_wrong_mac_unreachable_or_old_receiver_means_unknown_and_no_local_fallback(self):
        self.join()
        self.remote_id = "CCCC-3"
        self.assertIn("UUID", self.add("worker", status=2))
        self.assertFalse(self.there.exists())
        self.ask.side_effect = remote.Unreachable("cannot reach worker", "wake it")
        self.assertIn("cannot reach", self.add("worker", status=2))
        inventory = json.loads(self.qk("vm", "list", "--json", status=2))
        self.assertIn("error", inventory["hosts"][1])
        self.assertNotIn("registrations", inventory["hosts"][1])
        self.ask.side_effect = None
        self.ask.return_value = {"version": 0, "registrations": []}
        self.add("worker", status=2)
        self.assertFalse(self.registry.path.exists())

    def test_a_paused_mac_that_is_away_is_offline_in_the_inventory_and_no_problem(self):
        def away(ssh, request, *, unsent=False, **_):  # as remote.ask raises for a Mac ssh cannot reach
            if unsent: raise remote.Unreachable("cannot reach worker", "wake it")
            raise remote.Misconfigured("cannot reach worker", "wake it")
        self.join()
        self.ask.side_effect = away
        lost = json.loads(self.qk("list", "--environments", "--json", status=2))
        self.assertIn("error", lost["hosts"][1])
        farm.pause("worker")
        found = json.loads(self.qk("list", "--environments", "--json"))
        self.assertEqual((found["problems"], found["hosts"][1]["state"], found["hosts"][1]["offline"]),
                         ([], "paused", "cannot reach worker"))
        self.assertNotIn("registrations", found["hosts"][1])
        self.assertIn("  offline: cannot reach worker\n", self.qk("list", "--environments"))

    def test_the_sender_does_not_publish_private_or_malformed_fields_from_a_receiver(self):
        self.join()
        self.add("worker")
        reply = self.answer("worker.invalid", {"environments": {
            "version": 1, "parentId": self.remote_id, "operation": "list"}})
        self.ask.side_effect = None
        self.ask.return_value = reply
        reply["registrations"][0].update(source="hidden", leases={"token": "active"})
        output = self.qk("vm", "list", "--json")
        self.assertNotIn("hidden", output)
        self.assertNotIn("token", output)
        reply["registrations"][0]["contract"]["unexpected"] = "hidden"
        output = self.qk("vm", "list", "--json", status=2)
        self.assertNotIn("hidden", output)
        self.assertIn("error", json.loads(output)["hosts"][1])

    def test_project_commands_cannot_change_either_registry_or_supply_provider_results(self):
        self.join()
        for key in (cli.PROJECT_CHECKOUT_VARIABLE, resources.TOKEN, remote.DISPATCHER, remote.QUEUE_GATE, cli.SELF_LANE):
            with self.subTest(key=key), patch.dict(os.environ, {key: "project"}):
                for name in ("here", "worker"):
                    self.assertIn("only the operator", self.add(name, status=2))
        self.ask.assert_not_called()
        for args in (("--capacity", "0"), ("--os", "/private/home"), ("--runner-protocol", "-1")):
            self.add("here", *args, status=2)
        request = {"version": 1, "parentId": "AAAA-1", "operation": "add", "provider": VM[0], "profile": VM[1],
                   "definition": dict(DEFINITION, verifiedAt="today")}
        self.assertIn("error", host.answer({"environments": request}))
        self.assertFalse(self.registry.path.exists())

    def test_a_command_submitted_as_a_project_lane_cannot_register_an_environment(self):
        project = self.base / "project"
        project.mkdir()
        lane = {"command": ["qk", "farm", "vm", "add", VM[1], "--host", "here", "--tart-template", "books-base"]}
        (project / "queuekeeper.json").write_text(json.dumps({
            "schemaVersion": 1, "name": "example", "plugins": [], "lanes": {"change": lane}}))
        with patch.object(cli, "load_plugins", return_value=None), patch.object(cli, "refresh_policy", return_value="p"), \
                patch.object(cli, "source_identity", return_value={}), host_isolation.unrecorded(), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["--project", str(project), "run", "--here", "change"]), 2)
        self.assertIn("only the operator", (project / ".build/queuekeeper/change/run.log").read_text())
        self.assertFalse(self.registry.path.exists())

    def test_the_standalone_receiver_uses_its_own_directory_and_refuses_a_dispatched_command(self):
        request = {"environments": {"version": 1, "parentId": "AAAA-1", "operation": "add",
                                    "provider": VM[0], "profile": VM[1], "definition": DEFINITION}}
        def answer(**env):
            return json.loads(subprocess.check_output([sys.executable, host.__file__, json.dumps(request)],
                                                      env={**os.environ, **env}, text=True))
        self.assertIn("error", answer(QUEUEKEEPER_DISPATCHED_FROM="project"))
        self.assertFalse(self.registry.path.exists())
        self.assertEqual(answer()["registrations"][0]["state"], "pending")
        self.assertTrue(self.registry.path.is_file())
