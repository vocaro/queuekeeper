"""All Tart baseline commands, images and guests here are synthetic."""
import contextlib
import json
import os
from pathlib import Path
import shutil
from types import SimpleNamespace
from unittest.mock import Mock, patch

import host_isolation
from queuekeeper import farm, farm_vm, offload_host as host, remote, resources
from queuekeeper_mac_desktop import tart_baseline as baseline, tart_host as tart
from test_support.guest_desktop import Login, profile
from test_support.environments import BUDGET, CONTRACT, DEFINITION, PrivateMac, VM


REAL_RESTORE = baseline.restore_image


class Baseline(PrivateMac):
    def setUp(self):
        super().setUp()
        self.registry = host.EnvironmentRegistry()
        self.here.mkdir()
        self.home = self.base / "login"
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, {"TART_HOME": str(self.home / ".tart")}))
        self.baselines = baseline.Baselines(self.registry, self.home)
        self.baselines.vms.mkdir(parents=True)
        self.recipe_dir = self.here / "tart-baselines"
        self.recipe_dir.mkdir()
        self.recipe_file = self.recipe_dir / (VM[1] + ".json")
        self.recipe = {"contract": CONTRACT, "capacity": 1, "osBuild": "24E248", "xcodeBuild": "16E140",
                       "xcodePath": "/Applications/Xcode.app", "runnerPath": "/usr/local/bin/qk-guest",
                       "runnerSha256": "a" * 64, "runnerVersion": "1.0", "accountState": "pre-consent",
                       "guiGrants": [], "template": DEFINITION["source"], "ipsw": None}
        self.approve()
        (self.here / host.ENVIRONMENT_LIMITS).write_text(json.dumps(BUDGET))
        self.installation = {"executable": str(self.home / "fake-tart"), "version": "2.18.0", "sha256": "b" * 64,
                             "runOptions": ["--net-fd"], "baselineCommands": ["exec"],
                             "baselineRunOptions": ["--no-audio", "--no-graphics", "--no-usb-accessories", "--no-clipboard"]}
        self.discovery = {"action": "use-existing", "installation": self.installation,
                          "platform": {"macOS": "15.4", "appleSilicon": True, "virtualization": True}}
        self.enterContext(patch.object(self.baselines.tool, "plan", return_value=self.discovery))
        self.enterContext(patch.object(host, "output", return_value=str(16 << 30)))
        self.enterContext(patch.object(host, "environment_space", return_value=(200, 100)))
        self.enterContext(patch.object(host, "memory_level", return_value=1))
        self.enterContext(patch.object(baseline.shutil, "disk_usage", return_value=SimpleNamespace(free=100 << 30)))
        self.enterContext(patch.object(host, "environment_supervisor", return_value={"pid": 1, "token": "f" * 32,
                                                                                     "boot": "fixture-boot", "start": "1"}))
        self.enterContext(patch.object(remote, "here_unfit", return_value=None))
        self.admitted = False
        self.enterContext(patch.object(resources, "Admission", side_effect=self.admit))
        self.calls = []
        self.enterContext(patch.object(self.baselines, "cli", side_effect=self.cli))
        self.probes = self.enterContext(patch.object(self.baselines, "probe", side_effect=self.probe))
        self.restore = self.enterContext(patch.object(baseline, "restore_image", return_value={"os": "15.4", "build": "24E248",
                                  "url": "https://updates.apple.com/fixture.ipsw"}))
        self.template = self.vm(DEFINITION["source"])
        self.request = {"profile": VM[1], "ipsw": None, "template": self.template.name}
        self.registry.change("add", *VM, DEFINITION)

    def approve(self): self.recipe_file.write_text(json.dumps(self.recipe))

    @contextlib.contextmanager
    def admit(self, *args, **kwargs):
        self.assertTrue(kwargs["exclusive"])
        self.assertFalse(self.admitted)
        self.admitted = True
        try: yield SimpleNamespace(maximum=4, model=True)
        finally: self.admitted = False

    def vm(self, name):
        path = self.baselines.vm(name)
        path.mkdir()
        for file in baseline.FILES: (path / file).write_text(file)
        return path

    def cli(self, installation, *words, **kwargs):
        self.calls.append(words)
        self.assertEqual(installation, self.installation)
        command, name, *args = words
        if command == "get":
            self.assertTrue(self.baselines.vm(name).is_dir())
            return json.dumps({"OS": "darwin", "State": "stopped", "Running": False, "Memory": 2048})
        self.assertTrue(self.admitted)
        if command == "clone": shutil.copytree(self.baselines.vm(name), self.baselines.vm(args[0]))
        elif command == "delete":
            self.assertTrue(name.startswith("qk-probe-"))
            shutil.rmtree(self.baselines.vm(name))
        elif command == "create": self.vm(name)
        else: self.fail("unexpected synthetic operation")
        return ""

    def probe(self, plan, recipe, name):
        self.assertTrue(self.admitted)
        self.assertTrue(name.startswith("qk-probe-"))
        self.assertEqual(host.environment_reservations(4), (set(range(4)), True))
        (self.baselines.vm(name) / "disk.img").write_text("guest-private state")
        self.assertEqual((self.template / "disk.img").read_text(), "disk.img")
        return {"osBuild": recipe["osBuild"], "runnerVersion": recipe["runnerVersion"]}

    def plan(self, **changes): return self.baselines.plan(dict(self.request, **changes))

    def apply(self, **changes):
        request = dict(self.request, **changes)
        return self.baselines.apply(request, tart.plan_id(self.baselines.plan(request)))

    def registration(self): return self.registry.find(self.registry.read(), VM)

    def test_import_clones_only_and_is_idempotent(self):
        plan = self.plan()
        self.assertEqual(plan["action"], "qualify")
        self.assertEqual(self.registration()["verifiedAt"], None)
        self.assertEqual(self.apply()["action"], "ready")
        record = self.registration()
        self.assertEqual(record["baselineId"], plan["baselineId"])
        self.assertEqual(record["ownership"], "imported")
        self.assertEqual(self.apply()["action"], "ready")
        self.probes.assert_called_once()
        self.restore.assert_not_called()
        self.assertEqual(list(self.baselines.vms.iterdir()), [self.template])
        self.assertEqual(host.environment_reservations(4), (set(), False))
        self.assertEqual(self.registry.summary(self.registry.read())["registrations"][0]["state"], "ready")
        self.assertNotIn("baseline", self.registry.summary(self.registry.read())["registrations"][0])

    def test_recipe_and_template_changes_refuse_reviewed_plan(self):
        plan = self.plan()
        self.recipe["runnerSha256"] = "c" * 64
        self.approve()
        with self.assertRaisesRegex(ValueError, "plan changed"):
            self.baselines.apply(self.request, tart.plan_id(plan))
        self.assertEqual(self.apply()["action"], "ready")
        (self.template / "disk.img").write_text("altered")
        self.assertIn("drift", self.plan()["reason"])
        self.probes.assert_called_once()

    def test_independent_attempts_and_failed_replacement_keep_prior_generation(self):
        self.apply()
        old = self.registration()
        other = self.vm("other-base")
        self.recipe["template"] = other.name
        self.approve()
        self.probes.side_effect = ValueError("guest baseline probe did not confirm permissions")
        with self.assertRaisesRegex(ValueError, "permissions"):
            self.apply(template=other.name)
        self.assertEqual(self.registration(), old)
        self.assertEqual(host.environment_reservations(4), (set(), False))
        self.probes.side_effect = self.probe
        self.assertEqual(self.apply(template=other.name)["action"], "ready")
        self.assertNotEqual(self.registration()["baselineId"], old["baselineId"])
        copies = [call[2] for call in self.calls if call[0] == "clone"]
        self.assertEqual(len(set(copies)), 3)
        self.assertEqual((other / "disk.img").read_text(), "disk.img")
        self.assertEqual((self.template / "disk.img").read_text(), "disk.img")

    def test_retry_same_generation_uses_a_different_writable_clone(self):
        identity = self.plan()["baselineId"]
        def fail_after_write(plan, recipe, name):
            self.probe(plan, recipe, name)
            raise ValueError("guest approval missing")
        self.probes.side_effect = fail_after_write
        with self.assertRaisesRegex(ValueError, "approval missing"): self.apply()
        self.probes.side_effect = self.probe
        self.assertEqual(self.apply()["action"], "ready")
        self.assertEqual(self.registration()["baselineId"], identity)
        self.assertEqual(len({call[2] for call in self.calls if call[0] == "clone"}), 2)
        self.assertEqual(list(self.baselines.vms.iterdir()), [self.template])

    def test_interrupted_create_keeps_charge_and_does_not_activate(self):
        original = self.registration()
        def interrupted(installation, *words, **kwargs):
            if words[0] == "clone": raise OSError("interrupted")
            return self.cli(installation, *words, **kwargs)
        with patch.object(self.baselines, "cli", side_effect=interrupted):
            with self.assertRaises(OSError): self.apply()
        self.assertEqual(self.registration(), original)
        self.assertEqual(host.environment_reservations(4), (set(range(4)), True))
        self.assertIn("interrupted", self.plan()["reason"])

    def test_recover_known_probe_after_new_boot_without_touching_original(self):
        def interrupted(installation, *words, **kwargs):
            if words[0] == "delete": raise ValueError("interrupted cleanup")
            return self.cli(installation, *words, **kwargs)
        with patch.object(self.baselines, "cli", side_effect=interrupted):
            with self.assertRaisesRegex(ValueError, "interrupted cleanup"): self.apply()
        journal = self.registry.read()["baselineSetups"]
        [name] = journal
        self.assertIsNotNone(journal[name]["identity"])
        request = {"profile": VM[1], "planId": None}
        with patch.object(host, "output", return_value="fixture-boot"):
            self.assertEqual(self.baselines.recover(request)["action"], "pending")
        def cleanup(installation, *words, **kwargs):
            if words[0] == "delete":
                self.assertEqual(words[1], name)
                self.assertEqual(host.environment_reservations(4), (set(range(4)), True))
                shutil.rmtree(self.baselines.vm(name))
                return ""
            return self.cli(installation, *words, **kwargs)
        with patch.object(host, "output", return_value="new-boot"), \
                patch.object(self.baselines, "cli", side_effect=cleanup):
            plan = self.baselines.recover(request)
            self.assertEqual(plan["disposition"], "delete-probe")
            self.assertEqual(self.baselines.recover(dict(request, planId=tart.plan_id(plan)))["action"], "ready")
        self.assertTrue(self.template.is_dir())
        self.assertIsNone(self.registration()["verifiedAt"])
        self.assertEqual(host.environment_reservations(4), (set(), False))

    def test_old_host_and_capable_first_boot_both_use_attended_credentials(self):
        plan = self.plan(template=None, ipsw="latest")
        self.assertFalse(plan["firstBootAvailable"])
        self.discovery["platform"]["macOS"] = "27.0"
        self.installation["runOptions"].append("--provisioning-opts")
        self.restore.return_value.update(os="27.0", build="27A111")
        plan = self.plan(template=None, ipsw="latest")
        self.assertTrue(plan["firstBootAvailable"])
        self.assertEqual(plan["provisioning"], "attended")
        self.assertEqual(self.apply(template=None, ipsw="latest")["action"], "attended")
        self.assertEqual(self.apply(template=None, ipsw="latest")["action"], "attended")
        self.assertEqual(sum(call[0] == "create" for call in self.calls), 1)
        self.probes.assert_not_called()
        self.assertIsNone(self.registration()["verifiedAt"])

    def test_insufficient_disk_missing_approval_and_tart_are_distinct(self):
        with patch.object(baseline.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
            self.assertIn("disk", self.plan()["reason"])
        self.recipe["template"] = None
        self.approve()
        self.assertIn("approval", self.plan()["reason"])
        with patch.object(self.baselines.tool, "plan", return_value={"action": "manual", "reason": "missing Tart"}):
            self.assertEqual(self.plan()["reason"], "missing Tart")
        self.assertFalse(any(call[0] in ("clone", "create") for call in self.calls))

    def test_remote_dispatch_names_exact_parent_and_does_not_run_here(self):
        mac = {"name": "worker", "id": "OTHER", "ssh": "fixture.invalid"}
        with patch.object(farm, "environment_parent", return_value=mac), \
                patch.object(remote, "toolkit_qk", return_value=0) as send, \
                patch.object(farm_vm.subprocess, "run", side_effect=AssertionError("local process")):
            self.assertEqual(farm.main(["vm", "setup", VM[1], "--host", "worker", "--from-template", "base", "--plan"]), 0)
        self.assertEqual(send.call_args.args[0], mac["ssh"])
        self.assertIn("OTHER", send.call_args.args[1])

    def test_probe_uses_guest_transport_and_redacts_unapproved_output(self):
        plan = self.plan()
        observed = {"runnerVersion": "1.0", "runnerProtocol": 1, "accountState": "pre-consent", "guiGrants": [],
                    "gui": False, "network": "none", "hostShares": False, "personalAccounts": False,
                    "reusableSigningKeys": False, "testIdentity": True}
        child = Mock()
        child.poll.return_value = None
        calls = []
        def guest(installation, *words, **kwargs):
            calls.append(words)
            if words[0] == "stop": return ""
            self.assertEqual(words[:2], ("exec", "qk-probe-fake"))
            if words[2] == "/usr/bin/true": return ""
            if words[2] == "/usr/bin/sw_vers": return "24E248" if words[3] == "-buildVersion" else "15.4"
            if words[2] == "/usr/bin/shasum": return self.recipe["runnerSha256"] + "  runner"
            if words[2].endswith("/xcodebuild"): return "Xcode 16.3\nBuild version 16E140"
            if words[2] == self.recipe["runnerPath"]: return json.dumps(observed)
            self.fail("unexpected guest operation")
        with patch.object(baseline.subprocess, "Popen", return_value=child) as boot, \
                patch.object(self.baselines, "cli", side_effect=guest):
            result = baseline.Baselines.probe(self.baselines, plan, self.recipe, "qk-probe-fake")
            self.assertEqual(result["accountState"], "pre-consent")
            argv = boot.call_args.args[0]
            self.assertIn("--net-fd", argv)
            self.assertIn("--no-clipboard", argv)
            self.assertNotIn("--dir", argv)
            self.assertNotIn("--provisioning-opts", argv)
            self.assertEqual(calls[-1], ("stop", "qk-probe-fake"))
            observed["secret"] = "private fixture output"
            with self.assertRaisesRegex(ValueError, "did not meet the approved contract") as failed:
                baseline.Baselines.probe(self.baselines, plan, self.recipe, "qk-probe-fake")
            self.assertNotIn("private fixture output", str(failed.exception))

    def test_desktop_qualification_requires_a_real_session_exchange_and_restoration(self):
        plan = self.plan()
        self.recipe.update(profile('books'), contract=dict(CONTRACT, gui=True))
        self.approve()
        recipe = baseline.recipe_at(self.here, VM[1])
        probe = dict(runnerVersion='1.0', runnerProtocol=1, accountState='signed-out', guiGrants=recipe['guiGrants'],
                     gui=True, network='none', hostShares=False, personalAccounts=False, reusableSigningKeys=False,
                     testIdentity=True)
        child = Mock()
        child.poll.return_value = None

        def guest(installation, *words, **kwargs):
            if words[0] == 'stop': return ''
            self.assertEqual(words[:2], ('exec', 'qk-probe-fake'))
            if words[2] == '/usr/bin/true': return ''
            if words[2] == '/usr/bin/id': return '501' if words[3] == '-u' else 'staff'
            if words[2] == '/usr/bin/sw_vers': return '24E248' if words[3] == '-buildVersion' else '15.4'
            if words[2] == '/usr/bin/shasum': return recipe['runnerSha256'] + '  runner'
            if words[2].endswith('/xcodebuild'): return 'Xcode 16.3\nBuild version 16E140'
            if words[2] == recipe['runnerPath']: return json.dumps(probe)
            self.fail('unexpected guest operation')

        def endpoint(command, **options):
            self.assertEqual(command[:4], [self.installation['executable'], 'exec', '-i', 'qk-probe-fake'])
            return login.endpoint(command[4:], interactive=True, **options)

        with patch.object(baseline.subprocess, 'Popen', return_value=child), \
                patch.object(self.baselines, 'cli', side_effect=guest), patch.object(baseline.wire, 'call', side_effect=endpoint):
            login = Login()
            measured = baseline.Baselines.probe(self.baselines, plan, recipe, 'qk-probe-fake')
            self.assertEqual(measured['desktopProtocol'], 'desktop-v1-books')
            self.assertEqual(login.calls[-3:], ['probe-launcher', 'after-work', 'restore'])
            login = Login(fault='after-work', loginSession='wrong')
            with self.assertRaises(ValueError):
                baseline.Baselines.probe(self.baselines, plan, recipe, 'qk-probe-fake')
            login = Login(fault='restore', released=False)
            with self.assertRaises(ValueError):
                baseline.Baselines.probe(self.baselines, plan, recipe, 'qk-probe-fake')

    def test_approved_restore_image_resolution_checks_digest_and_build(self):
        path = self.home / "fixture.ipsw"
        path.write_bytes(b"synthetic restore image")
        self.recipe["ipsw"] = {"path": str(path), "sha256": tart.digest(path)}
        # The fixture patches restoration for all other cases. Restore only this function.
        with patch.object(baseline, "restore_image", REAL_RESTORE), \
                patch.object(baseline.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps({
                    "url": "file:///fixture.ipsw", "os": "15.4.0", "build": "24E248"}))) as resolve:
            found = baseline.restore_image("approved", self.recipe)
            self.assertEqual(found["sha256"], self.recipe["ipsw"]["sha256"])
            self.assertEqual(resolve.call_args.args[0][-1], str(path))
            path.write_bytes(b"different image")
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                baseline.restore_image("approved", self.recipe)
            resolve.assert_called_once()
