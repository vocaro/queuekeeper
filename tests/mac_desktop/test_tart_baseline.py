"""All Tart baseline commands, images and guests here are synthetic."""
import contextlib
import hashlib
import io
import hashlib
import json
import os
import plistlib
from pathlib import Path
import shutil
import stat
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import host_isolation
from queuekeeper import farm, farm_restart, offload_host as host, remote, resources
from queuekeeper_mac_desktop import farm_vm, tart_baseline as baseline, tart_host as tart, tart_runner, tart_bootstrap, tart_picker, tart_first_boot, tart_provisioning, tart_guest_copy
from test_support.guest_desktop import Login, profile
from test_support.environments import BUDGET, CONTRACT, DEFINITION, PrivateMac, VM


REAL_RESTORE = baseline.restore_image
REAL_APFS = baseline.apfs_volume
VOLUME = {"uuid": "12345678-1234-1234-1234-123456789abc", "internal": True, "mount": "/System/Volumes/Data"}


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
        self.enterContext(patch.object(baseline, "apfs_volume", return_value=True))
        self.disk = self.enterContext(patch.object(baseline, "volume_identity", return_value=VOLUME))
        self.enterContext(patch.object(baseline.shutil, "disk_usage", return_value=SimpleNamespace(free=100 << 30)))
        self.enterContext(patch.object(host, "environment_supervisor", return_value={"pid": 1, "token": "f" * 32,
                                                                                     "boot": "fixture-boot", "start": "1"}))
        self.enterContext(patch.object(remote, "here_unfit", return_value=None))
        self.admitted, self.deletable, self.endings = False, None, []
        self.enterContext(patch.object(resources, "Admission", side_effect=self.admit))
        self.calls = []
        self.enterContext(patch.object(self.baselines, "cli", side_effect=self.cli))
        self.probes = self.enterContext(patch.object(self.baselines, "probe", side_effect=self.probe))
        self.restore = self.enterContext(patch.object(baseline, "restore_image", return_value={"os": "15.4", "build": "24E248",
                                  "url": "https://updates.apple.com/fixture.ipsw"}))
        self.template = self.vm(DEFINITION["source"])
        self.request = {"profile": VM[1], "ipsw": None, "template": self.template.name}
        self.registry.change("add", *VM, DEFINITION)

    def approve(self):
        self.recipe_file.write_text(json.dumps(self.recipe))
        self.recipe_file.chmod(0o600)

    @contextlib.contextmanager
    def admit(self, *args, **kwargs):
        self.assertTrue(kwargs["exclusive"])
        self.assertFalse(self.admitted)
        self.admitted = True
        kind = None
        try: yield SimpleNamespace(maximum=4, model=True)
        except BaseException as error:
            kind = type(error)
            raise
        finally:
            self.admitted = False
            self.endings.append(resources.ending(kind))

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
        # A deletion takes no slot: the tool lock alone keeps setups away.
        self.assertTrue(self.admitted or name == self.deletable)
        if command == "clone": shutil.copytree(self.baselines.vm(name), self.baselines.vm(args[0]))
        elif command == "delete":
            self.assertTrue(name.startswith("qk-probe-") or name == self.deletable)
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

    def test_local_apfs_observation_requires_a_recognized_device_and_filesystem(self):
        # Exercise the production parser without querying the test machine's disks.
        with patch.object(baseline.subprocess, "run") as command:
            command.side_effect = [
                SimpleNamespace(stdout="Filesystem 512-blocks Used Available Capacity Mounted on\n/dev/disk3s1 100 1 99 1% /private/fixture"),
                SimpleNamespace(stdout=plistlib.dumps({"FilesystemType": "apfs"}))]
            self.assertTrue(REAL_APFS(self.home))
            command.side_effect = [SimpleNamespace(stdout="Filesystem 512-blocks Used Available Capacity Mounted on\nserver:/share 100 1 99 1% /private/fixture")]
            self.assertFalse(REAL_APFS(self.home))
            command.side_effect = [
                SimpleNamespace(stdout="Filesystem 512-blocks Used Available Capacity Mounted on\n/dev/disk3s1 100 1 99 1% /private/fixture"),
                SimpleNamespace(stdout=plistlib.dumps({"FilesystemType": "hfs"}))]
            self.assertFalse(REAL_APFS(self.home))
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

    def test_preparation_copies_stopped_source_and_preserves_prior_registration(self):
        self.apply()
        previous = self.registration()
        plan = self.plan(prepare=True)
        self.assertEqual(plan["action"], "copy")
        result = self.apply(prepare=True)
        self.assertEqual(result["action"], "attended")
        name = result["candidate"]
        self.assertEqual(self.registration(), previous)
        self.assertEqual(self.apply(prepare=True)["candidate"], name)
        candidate = self.baselines.vm(name)
        (candidate / "disk.img").write_text("prepared guest")
        self.assertEqual((self.template / "disk.img").read_text(), "disk.img")
        self.recipe["template"] = name
        self.approve()
        result = self.apply(template=name)
        self.assertEqual(result["action"], "ready")
        self.assertEqual(self.registration()["ownership"], "managed")
        self.assertEqual(self.registration()["baseline"]["sourceTemplate"]["template"], self.template.name)
        self.assertEqual(host.environment_reservations(4), (set(), False))
        self.assertEqual(len([call for call in self.calls if call[0] == "clone"]), 3)

    def test_interrupted_candidate_copy_is_journaled(self):
        previous = self.registration()
        def interrupted(installation, *words, **kwargs):
            if words[0] == "clone": raise OSError("interrupted")
            return self.cli(installation, *words, **kwargs)
        with patch.object(self.baselines, "cli", side_effect=interrupted):
            with self.assertRaises(OSError): self.apply(prepare=True)
        self.assertEqual(self.registration(), previous)
        self.assertIn("interrupted", self.plan(prepare=True)["reason"])
        self.assertEqual(host.environment_reservations(4), (set(range(4)), True))

    def test_stage_runner_on_managed_candidate_and_keep_ready_original(self):
        self.apply()
        previous = self.registration()
        candidate = self.apply(prepare=True)["candidate"]
        artifact = self.recipe_dir / tart_runner.RUNNER_VERSION
        artifact.write_bytes(b"synthetic runner executable")
        self.recipe.update(template=candidate, runnerVersion=tart_runner.RUNNER_VERSION, runnerPath=tart_runner.GUEST_PATH,
                           runnerSha256=tart.digest(artifact))
        self.approve()
        self.assertEqual(self.plan(template=candidate, stage=True)["action"], "stage")
        commands = []
        @contextlib.contextmanager
        def running(plan, name):
            self.assertEqual(name, candidate)
            self.assertTrue(self.admitted)
            self.assertEqual(host.environment_reservations(4), (set(range(4)), True))
            def read(*words):
                commands.append(words)
                if words == ("/usr/bin/id", "-u"): return "501"
                if words == ("/usr/bin/id", "-Gn"): return "staff"
                if words == ("/usr/bin/id", "-un"): return "qk-test"
                if words[0] == "/usr/bin/env": return "True"
                if words == ("/usr/bin/sw_vers", "-buildVersion"): return "24E248"
                if words == ("/usr/bin/sw_vers", "-productVersion"): return "15.4"
                if words[-1] == "-version": return "Xcode 16.3\nBuild version 16E140"
                if words[-1] == "-checkFirstLaunchStatus": return ""
                if words[-1] == "baseline-diagnostics":
                    return json.dumps({"runnerVersion": tart_runner.RUNNER_VERSION, "diagnosticProtocol": 1,
                        "testIdentity": "confirmed", "visibleFileKeysEmpty": "unknown", "primaryConsole": "loginwindow",
                        "localMounts": "confirmed", "noRoutableAddresses": "confirmed", "transportParent": "unknown", "guestWidePersonalAccounts": "unknown",
                        "guestWideSigningKeys": "unknown", "guestWidePrivacyGrants": "unknown", "allConsoleSessions": "unknown"})
                if words[0] == "/usr/bin/shasum": return self.recipe["runnerSha256"] + "  runner"
                if words[0] == "/usr/bin/otool": return "runner:\n /usr/lib/libSystem.B.dylib (compatibility version 1.0.0, current version 1.0.0)"
                if words[0] == "/usr/bin/codesign": return ""
                self.fail("unexpected guest command")
            yield read
        with patch.object(self.baselines, "running_guest", side_effect=running), \
                patch.object(baseline.wire, "call", return_value=SimpleNamespace(returncode=0, stdout=b"installed\n")) as send:
            result = self.apply(template=candidate, stage=True)
        self.assertEqual(result["action"], "attended")
        self.assertEqual(result["diagnostics"]["guestWidePrivacyGrants"], "unknown")
        self.assertEqual(send.call_args.kwargs["data"], artifact.read_bytes())
        self.assertEqual(send.call_args.args[0][:4], [self.installation["executable"], "exec", "-i", candidate])
        self.assertEqual(self.registration(), previous)
        self.assertEqual(host.environment_reservations(4), (set(), False))
        self.assertIn(("/usr/bin/codesign", "--verify", "--strict", self.recipe["runnerPath"]), commands)
        self.recipe["template"] = self.template.name
        self.approve()
        self.assertIn("QK-owned", self.plan(stage=True)["reason"])

    def test_a_recipe_that_asks_for_a_network_stays_pending(self):
        self.recipe["contract"] = dict(self.recipe["contract"], network="outbound")
        self.approve()
        plan = self.plan()
        self.assertEqual(plan["action"], "pending")
        self.assertIn("a VM has no network", plan["reason"])

    def test_picker_artifact_is_bound_to_plan_and_delivered_with_runner(self):
        self.apply()
        previous = self.registration()
        candidate = self.apply(prepare=True)["candidate"]
        artifact = self.recipe_dir / "qk-cli-4"
        artifact.write_bytes(b"synthetic runner")
        self.recipe.update(profile("picker"), contract=dict(CONTRACT, gui=True), template=candidate,
                           runnerVersion="qk-cli-4", runnerPath=tart_runner.GUEST_PATH,
                           runnerSha256=tart.digest(artifact))
        self.recipe["desktop"]["bundle"] = tart_picker.BUNDLE
        manifest = {"version": tart_picker.PICKER_VERSION, "bundle": tart_picker.BUNDLE,
                    "files": {name: "b" * 64 for name in tart_picker.FILES}}
        self.recipe["pickerArtifact"] = {"path": str(self.home / tart_picker.APP_NAME), "manifest": manifest}
        self.approve()

        @contextlib.contextmanager
        def running(plan, name):
            self.assertEqual(name, candidate)
            def read(*words):
                if words[0] == "/usr/bin/shasum": return self.recipe["runnerSha256"] + "  runner"
                if words[0] == "/usr/bin/otool": return "runner:\n /usr/lib/libSystem.B.dylib (compatibility version 1.0.0)"
                if words[0] == "/usr/bin/codesign": return ""
                if words[-1] == "baseline-diagnostics":
                    return json.dumps({"runnerVersion": "qk-cli-4", "diagnosticProtocol": 1,
                        "testIdentity": "confirmed", "visibleFileKeysEmpty": "unknown", "primaryConsole": "loginwindow",
                        "localMounts": "confirmed", "noRoutableAddresses": "confirmed", "transportParent": "unknown",
                        "guestWidePersonalAccounts": "unknown", "guestWideSigningKeys": "unknown",
                        "guestWidePrivacyGrants": "unknown", "allConsoleSessions": "unknown"})
                self.fail("unexpected guest command")
            yield read

        with (patch.object(tart_picker, "payload", return_value=b"approved picker"),
              patch.object(tart_picker, "verify_guest") as verify,
              patch.object(self.baselines, "running_guest", side_effect=running),
              patch.object(self.baselines, "check_bootstrap", return_value=["fixture-python"]),
              patch.object(baseline.wire, "call", return_value=SimpleNamespace(returncode=0, stdout=b"installed\n")) as send):
            plan = self.plan(template=candidate, stage=True)
            self.assertEqual(plan["action"], "stage")
            self.assertEqual(plan["pickerManifestId"], tart.plan_id(manifest))
            result = self.apply(template=candidate, stage=True)
        self.assertEqual(result["action"], "attended")
        self.assertEqual([call.kwargs["data"] for call in send.call_args_list], [artifact.read_bytes(), b"approved picker"])
        self.assertEqual(send.call_args_list[1].args[0][-1], tart_picker.STAGE)
        verify.assert_called_once()
        self.assertEqual(self.registration(), previous)
        self.recipe["desktop"]["bundle"] = "other.picker"
        self.approve()
        with self.assertRaisesRegex(ValueError, "packaged picker artifact"):
            baseline.recipe_at(self.here, VM[1])

    def bootstrap_fixture(self, candidate=None):
        if candidate is None: candidate = self.apply(prepare=True)["candidate"]
        self.recipe.update(template=candidate, runnerVersion=tart_runner.RUNNER_VERSION, runnerPath=tart_runner.GUEST_PATH)
        self.approve()
        if "--dir" not in self.installation["runOptions"]:
            self.installation["runOptions"].append("--dir")
        manifest = self.recipe_dir / (VM[1] + "-bootstrap.json")
        agent = self.home / "approved-agent"
        agent.write_bytes(b"synthetic approved agent")
        python = self.home / "approved-python"
        python.write_bytes(b"synthetic approved Python")
        manifest.write_text(json.dumps({"agent": {"path": str(agent), "sha256": tart.digest(agent)},
                                         "python": {"path": str(python), "sha256": tart.digest(python)}}))
        manifest.chmod(0o600)
        return candidate, agent

    def test_offline_bootstrap_preserves_source_and_records_only_offered_artifacts(self):
        self.apply()
        previous = self.registration()
        candidate, agent = self.bootstrap_fixture()
        reviewed = self.plan(template=candidate, bootstrap=True)
        self.assertEqual(reviewed["action"], "bootstrap")
        self.assertNotIn(str(agent), json.dumps(reviewed))
        def attended(plan, name, directory):
            self.assertTrue(self.admitted)
            self.assertEqual(name, candidate)
            self.assertEqual(set(file.name for file in directory.iterdir()),
                             {"tart-guest-agent", "python.pkg", tart_bootstrap.DAEMON_NAME})
            self.assertEqual((directory / "tart-guest-agent").read_bytes(), agent.read_bytes())
            daemon = plistlib.loads((directory / tart_bootstrap.DAEMON_NAME).read_bytes())
            self.assertEqual(daemon["UserName"], "qk-test")
            self.assertEqual(daemon["EnvironmentVariables"]["HOME"], "/Users/qk-test")
            self.assertEqual(daemon["ProgramArguments"], [tart_bootstrap.AGENT_PATH, "--run-rpc"])
            self.assertEqual(host.environment_reservations(4), (set(range(4)), True))
        with patch.object(self.baselines, "operator_console", return_value=True), \
                patch.object(self.baselines, "attended_guest", side_effect=attended):
            result = self.apply(template=candidate, bootstrap=True)
        self.assertEqual(result["action"], "attended")
        self.assertFalse(self.baselines.bootstrap_path(candidate).exists())
        self.assertEqual(self.registration(), previous)
        self.assertEqual((self.template / "disk.img").read_text(), "disk.img")
        self.assertEqual(self.baselines.managed_origin(candidate, VM[1])["bootstrapArtifacts"], reviewed["artifacts"])
        self.assertEqual(host.environment_reservations(4), (set(), False))

    def test_fresh_restore_bootstrap_and_qualification(self):
        self.restore_bootstrap_checks(fresh=True)

    def test_system_keychain_policy_reuses_unqualified_restore_and_restages(self):
        self.restore_bootstrap_checks(fresh=True, allow_system=True)

    def test_restore_bootstrap_checks_installed_agent_and_prerequisites_before_transfer(self):
        self.restore_bootstrap_checks(fresh=False)

    def restore_bootstrap_checks(self, fresh, allow_system=False):
        # Restore and attended material delivery have the same verification path
        # as a copied template; no synthetic success asserts guest-wide state.
        artifact = self.recipe_dir / tart_runner.RUNNER_VERSION
        artifact.write_bytes(b"synthetic compiled runner")
        self.recipe["runnerSha256"] = tart.digest(artifact)
        if fresh:
            image = self.home / "approved.ipsw"
            image.write_bytes(b"synthetic restore image")
            self.recipe.update(contract=dict(CONTRACT, mode=host.FRESH_MODE), template=None,
                               runnerVersion=tart_runner.RUNNER_VERSION, runnerPath=tart_runner.GUEST_PATH,
                               accountState="unknown", guiGrants=None,
                               ipsw={"path": str(image), "sha256": tart.digest(image)})
            self.installation["runOptions"].append("--dir")
            self.restore.return_value = {**self.recipe["ipsw"], "os": "15.4", "build": "24E248", "size": image.stat().st_size}
            self.approve()
            self.assertEqual(self.plan(template=None, ipsw="latest")["action"], "pending")
            with patch.object(baseline, "apfs_volume", return_value=False):
                self.assertIn("APFS", self.plan(template=None, ipsw="approved")["reason"])
        candidate = self.apply(template=None, ipsw="approved" if fresh else "latest")["template"]
        if fresh:
            self.assertEqual(self.apply(template=None, ipsw="approved")["template"], candidate)
            origin = self.baselines.managed_origin(candidate, VM[1])
            self.baselines.write_origin(candidate, {key: value for key, value in origin.items() if key != "freshProvisioning"})
            self.assertEqual(self.plan(template=None, ipsw="approved")["action"], "pending")
            self.baselines.write_origin(candidate, origin)
        candidate, _ = self.bootstrap_fixture(candidate)
        if fresh:
            manifest = self.recipe_dir / (VM[1] + "-bootstrap.json")
            xcode = self.home / "approved-xcode"
            xcode.write_bytes(b"synthetic approved Xcode")
            entries = json.loads(manifest.read_text())
            entries["xcode"] = {"path": str(xcode), "sha256": tart.digest(xcode)}
            manifest.write_text(json.dumps(entries))
        self.approve()
        self.assertIn("attended", self.plan(template=candidate, stage=True)["reason"])
        with patch.object(self.baselines, "operator_console", return_value=True), \
                patch.object(self.baselines, "attended_guest"):
            self.apply(template=candidate, bootstrap=True)
        materials = self.baselines.managed_origin(candidate, VM[1])["bootstrapArtifacts"]
        state = {"agent": "wrong", "python": "False", "xcode": False, "mounts": "confirmed", "keys": "unknown"}
        @contextlib.contextmanager
        def running(plan, name):
            self.assertTrue(self.admitted)
            self.assertTrue(name == candidate or (fresh and name.startswith("qk-probe-")))
            def guest(*words, timeout=60):
                if words == ("/usr/bin/id", "-u"): return "501"
                if words == ("/usr/bin/id", "-Gn"): return "staff"
                if words == ("/usr/bin/id", "-un"): return "qk-test"
                if words[-1] == tart_bootstrap.AGENT_PATH:
                    return state["agent"] + "  artifact"
                if words[-1].endswith(tart_bootstrap.DAEMON_NAME):
                    return materials[tart_bootstrap.DAEMON_NAME]["sha256"] + "  artifact"
                if words[0] == "/usr/bin/env":
                    if words[-1] == "mounts": return '{"other.local": 1}'
                    if words[-3] == tart_runner.KEYCHAIN_DETAIL:
                        self.assertEqual(timeout, 165)
                        if state.get("diagnosticFailure"): return '{"failure":"compile-failed"}'
                        return json.dumps({"testLogin": state.get("loginKeys", "unavailable"),
                                           "system": "private-key-present", "other": state.get("otherKeys", "not-listed")})
                    self.assertEqual(words[:5], ("/usr/bin/env", "-i",
                        "PATH=/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin", "python3", "-I"))
                    return state["python"]
                if words == ("/usr/bin/sw_vers", "-buildVersion"): return self.recipe["osBuild"]
                if words == ("/usr/bin/sw_vers", "-productVersion"): return "15.4"
                if words[-1] == "-version": return "Xcode 16.3\nBuild version 16E140"
                if words[-1] == "-checkFirstLaunchStatus":
                    if not state["xcode"]: raise ValueError("synthetic first launch incomplete")
                    return ""
                if words[0] == "/usr/bin/shasum": return self.recipe["runnerSha256"] + "  runner"
                if words[0] == "/usr/bin/otool": return "runner:\n /usr/lib/libSystem.B.dylib (compatibility version 1.0.0, current version 1.0.0)"
                if words[0] == "/usr/bin/codesign": return ""
                if words[-1] == "baseline-diagnostics" or words[-2:] == ("baseline-probe", host.FRESH_MODE):
                    mode = {"mode": host.FRESH_MODE} if words[-1] == host.FRESH_MODE else {}
                    return json.dumps({**mode, "runnerVersion": tart_runner.RUNNER_VERSION, "diagnosticProtocol": 1,
                        "testIdentity": "confirmed", "visibleFileKeysEmpty": state["keys"], "primaryConsole": "loginwindow",
                        "localMounts": state["mounts"], "noRoutableAddresses": "confirmed", "transportParent": "confirmed",
                        "guestWidePersonalAccounts": "unknown", "guestWideSigningKeys": "unknown",
                        "guestWidePrivacyGrants": "unknown", "allConsoleSessions": "unknown"})
                self.fail("unexpected guest operation")
            yield guest
        with patch.object(self.baselines, "running_guest", side_effect=running), \
                patch.object(baseline.wire, "call", return_value=SimpleNamespace(returncode=0, stdout=b"installed\n")) as send:
            self.assertIn("agent or daemon differs", self.apply(template=candidate, stage=True)["reason"])
            state["agent"] = materials[tart_bootstrap.FILES["agent"]]["sha256"]
            self.assertIn("Python", self.apply(template=candidate, stage=True)["reason"])
            state["python"] = "True"
            self.assertIn("first launch", self.apply(template=candidate, stage=True)["reason"])
            send.assert_not_called()
            state["xcode"] = True
            if fresh:
                state["mounts"] = "refused"
                refused = self.apply(template=candidate, stage=True)
                self.assertEqual(refused["refusalDiagnostics"]["localMounts"], "refused")
                self.assertEqual(refused["refusalCategories"], {"mounts": {"other.local": 1}})
                self.assertNotIn("diagnostics", refused)
                self.assertFalse(self.registration()["verifiedAt"])
                self.assertEqual(self.baselines.managed_origin(candidate, VM[1])["freshProvisioning"]["events"][-1]["phase"], "stage-check")
                self.assertIn("incomplete", self.plan(template=candidate)["reason"])
                state["mounts"] = "confirmed"
                state["keys"] = "refused"
                state["diagnosticFailure"] = True
                missing = self.apply(template=candidate, stage=True)
                self.assertEqual(missing["keychainDiagnosticFailure"], "compile-failed")
                self.assertNotIn("refusalCategories", missing)
                self.assertNotIn("diagnostics", missing)
                state["diagnosticFailure"] = False
                refused = self.apply(template=candidate, stage=True)
                self.assertEqual(refused["refusalDiagnostics"]["visibleFileKeysEmpty"], "refused")
                self.assertEqual(refused["refusalCategories"]["fileKeychains"]["system"], "private-key-present")
                self.assertNotIn("diagnostics", refused)
                self.assertEqual(self.baselines.managed_origin(candidate, VM[1])["freshProvisioning"]["events"][-1]["phase"], "stage-check")
                if allow_system:
                    self.recipe["contract"]["systemKeychain"] = host.SYSTEM_KEYCHAIN_POLICY
                    self.approve()
                    self.assertEqual(self.plan(template=candidate, stage=True)["action"], "stage")
                    state["loginKeys"] = "private-key-present"
                    self.assertNotIn("diagnostics", self.apply(template=candidate, stage=True))
                    state["loginKeys"] = "not-listed"
                    state["otherKeys"] = "private-key-present"
                    self.assertNotIn("diagnostics", self.apply(template=candidate, stage=True))
                    state["otherKeys"] = "not-listed"
                else:
                    state["keys"] = "unknown"
                send.reset_mock()
            result = self.apply(template=candidate, stage=True)
            self.assertEqual(result["diagnostics"]["guestWideSigningKeys"], "unknown")
            self.assertEqual(result["diagnostics"]["transportParent"], "confirmed")
            send.assert_called_once()
            if fresh:
                self.probes.side_effect = lambda plan, recipe, name: baseline.Baselines.probe(self.baselines, plan, recipe, name)
                self.assertEqual(self.apply(template=candidate)["action"], "ready")
                registration = self.registration()
                self.assertEqual(registration["contract"]["mode"], host.FRESH_MODE)
                self.assertTrue(host.provisioning_id(registration["baseline"]["provisioningId"]))
                if allow_system:
                    self.assertEqual(registration["contract"]["systemKeychain"], host.SYSTEM_KEYCHAIN_POLICY)
                    self.assertEqual(registration["baseline"]["observations"]["fileKeychains"]["system"],
                                     "private-key-present")
                    self.assertEqual(registration["baseline"]["observations"]["visibleFileKeysEmpty"], "refused")
                self.assertEqual(registration["baseline"]["observations"]["guestWideSigningKeys"], "unknown")
                self.assertEqual(self.plan(template=candidate)["action"], "ready")
                (self.baselines.vm(candidate) / "disk.img").write_text("unmeasured modification")
                self.assertEqual(self.plan(template=candidate)["action"], "pending")
        if not fresh:
            self.assertFalse(self.registration().get("verifiedAt"))
            self.assertIn("qualificationLimit", self.plan(template=candidate))
        self.assertEqual(host.environment_reservations(4), (set(), False))

    def test_offline_bootstrap_drift_and_uncertain_shutdown(self):
        candidate, agent = self.bootstrap_fixture()
        request = dict(self.request, template=candidate, bootstrap=True)
        plan = self.baselines.plan(request)
        agent.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "plan changed"):
            self.baselines.apply(request, tart.plan_id(plan))
        self.assertFalse(self.registry.read().get("baselineSetups"))
        agent.write_bytes(b"synthetic approved agent")
        with patch.object(self.baselines, "operator_console", return_value=True), \
                patch.object(self.baselines, "attended_guest", side_effect=baseline.GuestStopUncertain("uncertain")):
            with self.assertRaises(baseline.GuestStopUncertain):
                self.apply(template=candidate, bootstrap=True)
        record = self.registry.read()["baselineSetups"][candidate]
        self.assertTrue(self.baselines.bootstrap_owned(candidate, record["bootstrapDirectory"]))
        self.assertEqual(host.environment_reservations(4), (set(range(4)), True))
        self.assertIn("interrupted", self.plan(template=candidate, bootstrap=True)["reason"])
        recovery = {"profile": VM[1], "planId": None}
        with patch.object(host, "output", return_value="new-boot"):
            plan = self.baselines.recover(recovery)
            self.assertEqual(plan["disposition"], "keep-candidate")
            self.assertEqual(self.baselines.recover(dict(recovery, planId=tart.plan_id(plan)))["action"], "ready")
        self.assertFalse(self.baselines.bootstrap_path(candidate).exists())
        self.assertTrue(self.baselines.vm(candidate).is_dir())

    def test_offline_bootstrap_preserves_older_manual_path(self):
        candidate, _ = self.bootstrap_fixture()
        self.discovery["platform"]["macOS"] = "12.7"
        plan = self.plan(template=candidate, bootstrap=True)
        self.assertEqual(plan["action"], "pending")
        self.assertIn("macOS 13", plan["reason"])
        self.assertIn("manual preparation", plan["reason"])
        self.assertFalse(self.registry.read().get("baselineSetups"))

    def test_offline_bootstrap_boots_with_only_private_read_only_share_and_disconnected_link(self):
        candidate, _ = self.bootstrap_fixture()
        plan = self.plan(template=candidate, bootstrap=True)
        directory = self.baselines.bootstrap_path(candidate)
        with patch.object(baseline.processes, "run", return_value=0) as boot:
            self.baselines.attended_guest(plan, candidate, directory)
        argv = boot.call_args.args[0]
        self.assertIn("--dir=bootstrap:" + str(directory) + ":ro", argv)
        self.assertIn("'--net-fd'", argv[3])
        self.assertIn("socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)", argv[3])
        self.assertNotIn("--net-softnet", argv)
        self.assertNotIn("--no-graphics", argv)
        self.assertEqual(boot.call_args.kwargs["timeout"], 3600)

    def provisioned_fixture(self):
        image = self.home / "approved.ipsw"
        image.write_bytes(b"synthetic restore image")
        artifact = self.recipe_dir / tart_runner.RUNNER_VERSION
        artifact.write_bytes(b"synthetic compiled runner")
        self.recipe.update(contract=dict(CONTRACT, os="macos-27.3", mode=host.FRESH_MODE), template=None,
                           runnerVersion=tart_runner.RUNNER_VERSION, runnerPath=tart_runner.GUEST_PATH,
                           runnerSha256=tart.digest(artifact), osBuild="26C62", firstBoot="provisioned",
                           accountState="unknown", guiGrants=None,
                           ipsw={"path": str(image), "sha256": tart.digest(image)})
        self.discovery["platform"]["macOS"] = "27.2"
        self.installation["version"] = tart_first_boot.TART_VERSION
        self.installation["runOptions"] += ["--dir", "--provisioning-opts"]
        self.restore.return_value = {**self.recipe["ipsw"], "os": "27.3", "build": "26C62", "size": image.stat().st_size}
        self.approve()
        return self.plan(template=None, ipsw="approved")

    def test_provisioned_first_boot_is_opt_in_and_rejects_old_host_or_strict_recipe(self):
        plan = self.provisioned_fixture()
        self.assertEqual(plan["action"], "create")
        self.assertEqual(plan["firstBoot"]["version"], tart_first_boot.FIRST_BOOT_VERSION)
        self.discovery["platform"]["macOS"] = "26.6"
        self.assertIn("macOS 27", self.plan(template=None, ipsw="approved")["reason"])
        self.discovery["platform"]["macOS"] = "27.2"
        self.installation["version"] = "2.42.0"
        self.assertIn("reviewed standalone Tart", self.plan(template=None, ipsw="approved")["reason"])
        self.recipe["contract"]["mode"] = host.STRICT_MODE
        self.recipe.update(accountState="pre-consent", guiGrants=[])
        self.approve()
        self.assertIn("fresh-provisioning CLI", self.plan(template=None, ipsw="approved")["reason"])
        self.assertFalse(self.registry.read().get("baselineSetups"))

    def provisioned_candidate(self, *, licensed=True):
        self.provisioned_fixture()
        candidate = self.apply(template=None, ipsw="approved")["template"]
        candidate, _ = self.bootstrap_fixture(candidate)
        manifest = self.recipe_dir / (VM[1] + "-bootstrap.json")
        xcode = self.home / "approved-xcode"
        xcode.write_bytes(b"synthetic approved Xcode")
        entries = json.loads(manifest.read_text())
        entries["xcode"] = {"path": str(xcode), "sha256": tart.digest(xcode)}
        manifest.write_text(json.dumps(entries))
        self.approve()
        if licensed: self.accept_license(xcode)
        return candidate, self.plan(template=candidate, bootstrap=True)

    def accept_license(self, xcode):
        tart_bootstrap.xcode_license(self.here, VM[1], self.recipe["xcodeBuild"], tart.digest(xcode))

    def test_provisioned_boot_pins_one_command_and_refuses_second_first_boot(self):
        candidate, plan = self.provisioned_candidate()
        self.assertEqual(plan["action"], "bootstrap")
        self.assertEqual(plan["firstBoot"]["version"], tart_first_boot.FIRST_BOOT_VERSION)

        def first_boot(reviewed, name, directory):
            self.assertTrue(self.admitted)
            self.assertEqual(name, candidate)
            installer = directory / tart_bootstrap.CLI_INSTALLER
            self.assertEqual(tart.digest(installer), reviewed["artifacts"][installer.name]["sha256"])
            launcher = directory / tart_bootstrap.CLI_LAUNCHER
            self.assertEqual(tart.digest(launcher), reviewed["artifacts"][launcher.name]["sha256"])
            self.assertEqual(launcher.stat().st_mode & 0o777, 0o755)
            self.assertIn(tart.digest(installer), launcher.read_text())
            for file, details in reviewed["artifacts"].items():
                if file not in (installer.name, launcher.name): self.assertIn(details["sha256"], installer.read_text())
            self.assertEqual(host.environment_reservations(4), (set(range(4)), True))
            (self.baselines.vm(name) / "disk.img").write_text("synthetic supervised first boot")

        with patch.object(self.baselines, "operator_console", return_value=True), \
                patch.object(self.baselines, "native_first_boot", side_effect=first_boot) as launch:
            self.assertEqual(self.apply(template=candidate, bootstrap=True)["action"], "attended")
            launch.assert_called_once()
        origin = self.baselines.managed_origin(candidate, VM[1])
        event = origin["freshProvisioning"]["events"][-1]
        self.assertEqual(event["firstBoot"], plan["firstBoot"])
        self.assertEqual(event["materials"], plan["artifacts"])
        self.assertFalse(self.baselines.bootstrap_path(candidate).exists())
        self.assertFalse(self.registration().get("verifiedAt"))
        self.assertEqual(host.environment_reservations(4), (set(), False))
        self.assertIn("never-booted", self.plan(template=candidate, bootstrap=True)["reason"])
        self.assertEqual(self.plan(template=candidate, stage=True)["action"], "stage")
        missing = json.loads(json.dumps(origin))
        del missing["bootstrapArtifacts"][tart_bootstrap.ROTATION_SOURCE]
        missing["freshProvisioning"]["events"][-1]["materials"] = missing["bootstrapArtifacts"]
        with self.assertRaisesRegex(ValueError, "history"):
            tart_provisioning.verify(missing, self.registry.parent, self.recipe, self.installation,
                                     self.baselines.inspect(self.installation, candidate))
        manual = json.loads(json.dumps(origin))
        manual["setupCredentialPolicy"] = tart_bootstrap.ROTATION_POLICY
        manual["bootstrapArtifacts"].pop(tart_bootstrap.AUTO_LOGIN_MARKER)
        manual_event = manual["freshProvisioning"]["events"][-1]
        manual_event["firstBoot"]["version"] = tart_first_boot.MANUAL_ROTATION_VERSION
        manual_event["materials"] = manual["bootstrapArtifacts"]
        tart_provisioning.verify(manual, self.registry.parent, self.recipe, self.installation,
                                 self.baselines.inspect(self.installation, candidate))
        missing_auto = json.loads(json.dumps(origin))
        missing_auto["bootstrapArtifacts"].pop(tart_bootstrap.AUTO_LOGIN_MARKER)
        missing_auto["freshProvisioning"]["events"][-1]["materials"] = missing_auto["bootstrapArtifacts"]
        with self.assertRaisesRegex(ValueError, "history"):
            tart_provisioning.verify(missing_auto, self.registry.parent, self.recipe, self.installation,
                                     self.baselines.inspect(self.installation, candidate))
        # Existing native-first-boot evidence predates the optional Finder launcher.
        historical = json.loads(json.dumps(manual))
        del historical["bootstrapArtifacts"][tart_bootstrap.CLI_LAUNCHER]
        del historical["bootstrapArtifacts"][tart_bootstrap.ROTATION_SOURCE]
        del historical["bootstrapArtifacts"][tart_bootstrap.ROTATION_GENERATION]
        del historical["setupCredentialPolicy"]
        historical["freshProvisioning"]["events"][-1]["firstBoot"]["version"] = tart_first_boot.HISTORICAL_VERSION
        historical["freshProvisioning"]["events"][-1]["materials"] = historical["bootstrapArtifacts"]
        proof, materials = tart_provisioning.verify(historical, self.registry.parent, self.recipe, self.installation,
                                                    self.baselines.inspect(self.installation, candidate))
        self.assertTrue(proof)
        self.assertNotIn(tart_bootstrap.CLI_LAUNCHER, materials)
        incomplete = dict(event["materials"])
        del incomplete[tart_bootstrap.CLI_INSTALLER]
        self.assertFalse(tart_bootstrap.valid_public(incomplete))
        other = self.baselines.plan({"profile": "other-profile", "ipsw": None, "template": candidate})
        self.assertIn("original profile", other["reason"])
        del self.recipe["firstBoot"]
        self.recipe["contract"]["mode"] = host.STRICT_MODE
        self.recipe.update(accountState="pre-consent", guiGrants=[])
        self.approve()
        self.assertIn("reviewed native fresh-provisioning recipe", self.plan(template=candidate)["reason"])

    def test_provisioned_desktop_requires_distinct_opt_in_and_pins_service_materials(self):
        self.provisioned_fixture()
        self.recipe["contract"]["gui"] = True
        self.recipe.update(accountState="signed-out", guiGrants=["automation", "accessibility", "screen-capture"],
                           desktop=profile("books")["desktop"])
        service_payload = self.home / "reviewed-desktop-payload"
        service_payload.write_bytes(b"private synthetic service payload")
        service_payload.chmod(0o600)
        installer = self.home / "reviewed-desktop-installer"
        installer.write_bytes(b"synthetic installer")
        self.recipe["desktopService"] = {"key": "a" * 64, "payloadSha256": tart.digest(service_payload),
                                         "installerSha256": tart.digest(installer), "agentSha256": hashlib.sha256(b"synthetic approved agent").hexdigest(),
                                         "serviceSha256": "c" * 64, "bootstrapSha256": "d" * 64, "pythonSha256": "e" * 64}
        self.approve()
        self.assertIn("provisioned-desktop", self.plan(template=None, ipsw="approved")["reason"])
        self.recipe["firstBoot"] = "provisioned-desktop"
        self.approve()
        plan = self.plan(template=None, ipsw="approved")
        self.assertEqual(plan["action"], "create")
        self.assertTrue(plan["desktopFirstBoot"])
        candidate = self.apply(template=None, ipsw="approved")["template"]
        self.bootstrap_fixture(candidate)
        manifest = self.recipe_dir / (VM[1] + "-bootstrap.json")
        xcode = self.home / "approved-xcode"
        xcode.write_bytes(b"synthetic Xcode")
        entries = json.loads(manifest.read_text())
        entries.update(xcode={"path": str(xcode), "sha256": tart.digest(xcode)},
                       **{"desktop-service": {"path": str(service_payload), "sha256": tart.digest(service_payload)},
                          "desktop-installer": {"path": str(installer), "sha256": tart.digest(installer)}})
        manifest.write_text(json.dumps(entries))
        self.approve()
        self.accept_license(xcode)
        plan = self.plan(template=candidate, bootstrap=True)
        self.assertEqual(plan["action"], "bootstrap")
        self.assertTrue(plan["desktopFirstBoot"])
        self.assertIn(tart_bootstrap.DESKTOP_FIRST_BOOT, plan["artifacts"])

        passwords = []
        def guest_boot(reviewed, name, directory):
            self.assertTrue(self.admitted)
            self.assertEqual(name, candidate)
            script = (directory / tart_bootstrap.CLI_INSTALLER).read_text()
            self.assertIn("desktop_setup=1", script)
            self.assertIn(tart.digest(service_payload), script)
            self.assertIn(tart.digest(installer), script)
            self.assertEqual(tart.digest(directory / tart_bootstrap.CLI_INSTALLER), reviewed["artifacts"][tart_bootstrap.CLI_INSTALLER]["sha256"])
            self.assertEqual((directory / tart_bootstrap.DESKTOP_FIRST_BOOT).read_bytes(), tart_bootstrap.DESKTOP_FIRST_BOOT_BYTES)
            shared = directory / tart_bootstrap.DESKTOP_PASSWORD
            self.assertEqual(shared.stat().st_mode & 0o777, 0o600)
            passwords.append(shared.read_text().strip())
            passwords.append((shared.parent / tart_bootstrap.ADMIN_PASSWORD).read_text().strip())
            self.assertNotEqual(*passwords)
            self.assertNotIn(passwords[1], script + json.dumps(reviewed))
            self.assertNotIn(passwords[0], script + json.dumps(reviewed))
            (self.baselines.vm(name) / "disk.img").write_text("synthetic desktop bootstrap")

        with patch.object(self.baselines, "operator_console", return_value=True), patch.object(self.baselines, "native_first_boot", side_effect=guest_boot):
            self.assertEqual(self.apply(template=candidate, bootstrap=True)["action"], "attended")
        origin = self.baselines.managed_origin(candidate, VM[1])
        self.assertEqual(origin["freshProvisioning"]["events"][-1]["materials"], plan["artifacts"])
        for password in passwords: self.assertRegex(password, "^[a-z]{4}-[a-z]{4}$")
        # An owner's own longer password is kept, and one the guest would refuse is refused here.
        own = tart_bootstrap.desktop_password_path(self.here, "qk-own-fixture")
        tart_bootstrap.write_private(own, "abcd-efgh-jkmn-pqrs\n")
        self.assertEqual(tart_bootstrap.desktop_password(self.here, "qk-own-fixture", create=True), "abcd-efgh-jkmn-pqrs")
        own.write_text("short\n")
        with self.assertRaisesRegex(ValueError, "unreadable"):
            tart_bootstrap.desktop_password(self.here, "qk-own-fixture", create=True)
        own.unlink()
        kept = tart_bootstrap.desktop_password_path(self.here, candidate)
        self.assertEqual(kept.stat().st_mode & 0o777, 0o600)
        for admin, password in enumerate(passwords):
            self.assertEqual(tart_bootstrap.desktop_password(self.here, candidate, create=True, admin=bool(admin)), password)
            self.assertEqual(stat.S_IMODE(tart_bootstrap.desktop_password_path(self.here, candidate, admin=bool(admin)).stat().st_mode), 0o600)
            self.assertNotIn(password, json.dumps(origin))
        manual = json.loads(json.dumps(origin))
        manual["setupCredentialPolicy"] = tart_bootstrap.ROTATION_POLICY
        manual["bootstrapArtifacts"].pop(tart_bootstrap.AUTO_LOGIN_MARKER)
        manual_event = manual["freshProvisioning"]["events"][-1]
        manual_event["firstBoot"]["version"] = tart_first_boot.MANUAL_ROTATION_VERSION
        manual_event["materials"] = manual["bootstrapArtifacts"]
        tart_provisioning.verify(manual, self.registry.parent, self.recipe, self.installation,
                                 self.baselines.inspect(self.installation, candidate))
        tampered = json.loads(json.dumps(origin))
        del tampered["bootstrapArtifacts"][tart_bootstrap.DESKTOP_FIRST_BOOT]
        tampered["freshProvisioning"]["events"][-1]["materials"] = tampered["bootstrapArtifacts"]
        with self.assertRaisesRegex(ValueError, "history"):
            tart_provisioning.verify(tampered, self.registry.parent, self.recipe, self.installation,
                                     self.baselines.inspect(self.installation, candidate))
        self.assertIn("never-booted", self.plan(template=candidate, bootstrap=True)["reason"])
        stage = self.plan(template=candidate, stage=True)
        self.assertEqual(stage["action"], "stage")
        self.assertTrue(stage["attendedDesktopStage"])
        self.assertNotIn("attendedDesktopStage", self.plan(template=candidate))
        self.assertFalse(self.registration().get("verifiedAt"))
        self.assertEqual(host.environment_reservations(4), (set(), False))
        diagnostic = {"testIdentity": "confirmed", "transportParent": "confirmed", "visibleFileKeysEmpty": "unknown"}
        status = {"testConsole": "confirmed", "booksAccountMenu": "sign-in-shown", "booksLibrary": "unknown",
                  "startingConditions": {"applicationHistory": "unknown"}}

        @contextlib.contextmanager
        def running(plan, name):
            self.assertTrue(plan["attendedDesktopStage"])
            self.assertEqual(name, candidate)
            def read(*words):
                if words[0] == "/usr/bin/shasum": return self.recipe["runnerSha256"] + "  runner"
                if words[0] == "/usr/bin/otool": return "runner:\n /usr/lib/libSystem.B.dylib (compatibility version 1.0.0)"
                if words[0] == "/usr/bin/codesign": return ""
                if words[-1] == "baseline-diagnostics": return "synthetic diagnostics"
                self.fail("unexpected guest command")
            yield read

        with (patch.object(self.baselines, "operator_console", return_value=True),
              patch.object(self.baselines, "running_guest", side_effect=running),
              patch.object(self.baselines, "show_desktop_password") as shown,
              patch.object(self.baselines, "announce") as announced,
              patch.object(self.baselines, "check_bootstrap", return_value=["fixture-python"]),
              patch.object(self.baselines, "attended_desktop_status", return_value=status),
              patch.object(baseline.wire, "call", return_value=SimpleNamespace(returncode=0, stdout=b"installed\n")),
              patch.object(tart_runner, "diagnostic", return_value=diagnostic),
              patch.object(tart_runner, "read_fresh", side_effect=ValueError("unverified fresh baseline")),
              patch.object(tart_runner, "refusal_details", return_value={})):
            # A failure after the runner is installed is reported as itself, and frees the Mac.
            with patch.object(self.baselines, "attended_desktop_status", side_effect=ValueError("wrong answer")), \
                    self.assertRaisesRegex(ValueError, "wrong answer"):
                self.apply(template=candidate, stage=True)
            self.assertEqual(self.registry.read().get("baselineSetups", {}), {})
            self.assertEqual(host.environment_reservations(4), (set(), False))
            with patch.object(self.baselines, "attended_desktop_status",
                              side_effect=baseline.GuestPrerequisiteUnavailable("did not answer")):
                self.assertEqual(self.apply(template=candidate, stage=True)["reason"], "did not answer")
            refused = self.apply(template=candidate, stage=True)
        shown.assert_called_with(candidate)
        self.assertIn("needs you", announced.call_args.args[0])
        for password in passwords: self.assertNotIn(password, json.dumps(refused) + str(announced.call_args_list))
        terminal = self.home / "synthetic-terminal"
        real = open
        with patch("builtins.open", side_effect=lambda path, *mode, **options: real(
                terminal if path == "/dev/tty" else path, *mode, **options)):
            self.baselines.show_desktop_password(candidate)
        for password in passwords: self.assertIn(password, terminal.read_text())
        self.assertNotIn("diagnostics", refused)
        self.assertEqual(refused["desktopStartingConditions"], status["startingConditions"])
        self.assertEqual(refused["desktopDiagnostics"]["booksLibrary"], "unknown")
        self.assertEqual(self.baselines.managed_origin(candidate, VM[1])["freshProvisioning"]["events"][-1]["phase"], "stage-check")
        self.assertFalse(self.registration().get("verifiedAt"))

    def set_up_desktop(self):
        """A desktop candidate after its first boot, set up with an earlier runner and service."""
        from queuekeeper_mac_desktop import tart_desktop_service
        with patch.object(tart_runner, "RUNNER_VERSION", "qk-cli-7"):
            self.provisioned_fixture()
            artifact = self.recipe_dir / "qk-cli-7"
            artifact.chmod(0o600)
            self.recipe["contract"]["gui"] = True
            self.recipe.update(accountState="signed-out", guiGrants=["automation", "accessibility", "screen-capture"],
                               desktop=profile("ui")["desktop"], firstBoot="provisioned-desktop")
            folder = self.recipe_dir / "earlier-service"
            folder.mkdir(mode=0o700)
            with patch.object(tart_desktop_service, "SOURCE", Path(tart_desktop_service.__file__)):
                tart_desktop_service.build(folder, self.recipe, artifact, "/approved/python3.14", "e" * 64,
                                           hashlib.sha256(b"synthetic approved agent").hexdigest())
            self.recipe["desktopService"] = json.loads((folder / tart_desktop_service.APPROVAL).read_bytes())
            self.approve()
            candidate = self.apply(template=None, ipsw="approved")["template"]
            self.bootstrap_fixture(candidate)
            manifest = self.recipe_dir / (VM[1] + "-bootstrap.json")
            xcode = self.home / "approved-xcode"
            xcode.write_bytes(b"synthetic Xcode")
            entries = json.loads(manifest.read_text())
            for key, path in (("xcode", xcode), *((key, folder / name) for key, name in tart_bootstrap.DESKTOP_FILES.items())):
                entries[key] = {"path": str(path), "sha256": tart.digest(path)}
            manifest.write_text(json.dumps(entries))
            self.accept_license(xcode)
            def boot(reviewed, name, directory): (self.baselines.vm(name) / "disk.img").write_text("first boot")
            with patch.object(self.baselines, "operator_console", return_value=True), \
                    patch.object(self.baselines, "native_first_boot", side_effect=boot):
                self.apply(template=candidate, bootstrap=True)
        return candidate

    def update_service(self):
        from queuekeeper_mac_desktop import tart_desktop_service
        def build(path):
            path.write_bytes(b"new runner")
            path.chmod(0o600)
            return tart.digest(path)
        with patch.object(tart_runner, "build", side_effect=build):
            changed = tart_desktop_service.update(self.here, VM[1])
        self.recipe = json.loads(self.recipe_file.read_text())
        return changed

    @contextlib.contextmanager
    def staging(self, *, answer=b"replaced\n", status=None):
        """The guest of one attended stage, whose disk changes as it runs."""
        observed = {"runnerVersion": tart_runner.RUNNER_VERSION, "diagnosticProtocol": 1, "testIdentity": "confirmed",
                    "visibleFileKeysEmpty": "unknown", "primaryConsole": "test-user-present", "localMounts": "confirmed",
                    "noRoutableAddresses": "confirmed", "transportParent": "confirmed", "guestWidePersonalAccounts": "unknown",
                    "guestWideSigningKeys": "unknown", "guestWidePrivacyGrants": "unknown", "allConsoleSessions": "unknown"}
        sent = []
        @contextlib.contextmanager
        def running(plan, name):
            disk = self.baselines.vm(name) / "disk.img"
            disk.write_text(disk.read_text() + " and one more")
            def read(*words):
                if words[0] == "/usr/bin/shasum": return self.recipe["runnerSha256"] + "  runner"
                if words[0] == "/usr/bin/otool": return "runner:\n /usr/lib/libSystem.B.dylib (compatibility version 1.0.0)"
                if words[0] == "/usr/bin/codesign": return ""
                if words[-1] == "baseline-diagnostics": return json.dumps(observed)
                self.fail("unexpected guest command")
            yield read
        def call(words, *, data, **options):
            from queuekeeper_mac_desktop import tart_desktop_service
            if tart_desktop_service.REPLACE not in words:
                self.assertEqual(words[-2:], [self.recipe["runnerSha256"], self.recipe["previousService"]["runnerSha256"]])
                return SimpleNamespace(returncode=0, stdout=b"installed\n")
            self.assertNotIn(json.loads(data)["password"], " ".join(words))
            sent.append(json.loads(data))
            return SimpleNamespace(returncode=0, stdout=answer)
        with (patch.object(self.baselines, "operator_console", return_value=True),
              patch.object(self.baselines, "running_guest", side_effect=running),
              patch.object(self.baselines, "show_desktop_password"), patch.object(self.baselines, "announce"),
              patch.object(self.baselines, "check_bootstrap", return_value=["fixture-python"]),
              patch.object(self.baselines, "attended_desktop_status", side_effect=[status or dict(self.GRANTED, startingConditions={})]),
              patch.object(baseline.wire, "call", side_effect=call),
              patch.object(tart_runner, "read_fresh", return_value=observed), patch("sys.stderr", new_callable=io.StringIO)):
            yield sent

    def phases(self, candidate):
        return [event["phase"] for event in self.baselines.managed_origin(candidate, VM[1])["freshProvisioning"]["events"]]

    def test_a_desktop_service_is_replaced_in_the_vm_and_its_record_follows(self):
        candidate = self.set_up_desktop()
        self.assertIn("tart_desktop_service update", self.plan(template=candidate, stage=True)["reason"])
        earlier = self.recipe
        self.assertTrue(self.update_service())
        self.assertFalse(self.update_service())
        self.assertEqual(self.recipe["previousService"]["desktopService"], earlier["desktopService"])
        self.assertNotEqual(self.recipe["desktopService"]["key"], earlier["desktopService"]["key"])
        for path in (self.recipe_file, self.recipe_dir / (VM[1] + "-bootstrap.json")):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertIn("--prepare-runner", self.plan(template=candidate)["reason"])
        plan = self.plan(template=candidate, stage=True)
        self.assertEqual((plan["action"], plan["replacesService"]["runnerVersion"]), ("stage", "qk-cli-7"))
        for service in (earlier["desktopService"], self.recipe["desktopService"]): self.assertNotIn(service["key"], json.dumps(plan))
        # A VM that refuses keeps the record of the service it has, and can be tried again.
        with self.staging(answer=b"refused\n"):
            self.assertIn("not the reviewed earlier one", self.apply(template=candidate, stage=True)["reason"])
        self.assertEqual(self.phases(candidate), ["restored", "attended", "stage-check"])
        with self.staging() as sent:
            result = self.apply(template=candidate, stage=True)
        self.assertEqual(result["reason"], "runner staged; scoped diagnostics are not guest-wide qualification")
        self.assertEqual([(each["previousSha256"], each["payloadSha256"]) for each in sent],
                         [(earlier["desktopService"]["payloadSha256"], self.recipe["desktopService"]["payloadSha256"])])
        self.assertEqual(self.phases(candidate), ["restored", "attended", "stage-check", "service-replaced", "staged"])
        self.assertEqual(self.plan(template=candidate)["action"], "qualify")
        self.assertNotIn("replacesService", self.plan(template=candidate, stage=True))
        # The record cannot be made to say that anything but the service changed.
        origin = self.baselines.managed_origin(candidate, VM[1])
        changed = json.loads(json.dumps(origin))
        changed["freshProvisioning"]["events"][3]["materials"]["python.pkg"]["size"] += 1
        changed["bootstrapArtifacts"] = changed["freshProvisioning"]["events"][3]["materials"]
        with self.assertRaisesRegex(ValueError, "history"):
            tart_provisioning.verify(changed, self.registry.parent, self.recipe, self.installation,
                                     self.baselines.inspect(self.installation, candidate))

    def test_replacing_a_ready_vms_service_makes_it_qualify_again(self):
        candidate = self.set_up_desktop()
        self.update_service()
        with self.staging(): self.apply(template=candidate, stage=True)
        measure = lambda plan, recipe, name: {**self.probe(plan, recipe, name), "desktopProtocol": "desktop-v1-ui"}
        with patch.object(self.baselines, "probe", side_effect=measure): self.apply(template=candidate)
        self.assertEqual(self.plan(template=candidate)["action"], "ready")
        self.assertIn("ready baseline", self.plan(template=candidate, stage=True)["reason"])
        (self.recipe_dir / tart_runner.RUNNER_VERSION).unlink()
        with patch.object(tart_runner, "RUNNER_VERSION", "qk-cli-9"), \
                patch.object(tart_runner, "PACKAGED_RUNNER_VERSIONS", (*tart_runner.PACKAGED_RUNNER_VERSIONS, "qk-cli-9")):
            self.assertTrue(self.update_service())
            plan = self.plan(template=candidate, stage=True)
            self.assertIn("qualifies again", plan["reason"])
            self.assertTrue(self.registration()["verifiedAt"])
            with self.staging(): self.apply(template=candidate, stage=True)
            self.assertIsNone(self.registration()["verifiedAt"])
            self.assertEqual(self.phases(candidate)[-4:], ["service-replaced", "staged", "service-replaced", "staged"])
            self.assertEqual(self.plan(template=candidate)["action"], "qualify")

    def test_a_stage_that_fails_leaves_a_record_that_the_next_one_can_follow(self):
        candidate = self.set_up_desktop()
        self.update_service()
        with self.staging(), patch.object(tart_runner, "check_executable", side_effect=ValueError("wrong runner")), \
                self.assertRaisesRegex(ValueError, "wrong runner"):
            self.apply(template=candidate, stage=True)
        self.assertEqual(self.phases(candidate)[-2:], ["attended", "service-replaced"])
        self.assertNotIn("replacesService", self.plan(template=candidate, stage=True))
        with self.staging(), patch.object(tart_runner, "check_executable", side_effect=ValueError("wrong runner")), \
                self.assertRaisesRegex(ValueError, "wrong runner"):
            self.apply(template=candidate, stage=True)
        self.assertEqual(self.phases(candidate)[-1], "stage-interrupted")
        with self.staging() as sent: self.apply(template=candidate, stage=True)
        self.assertEqual((sent, self.phases(candidate)[-1]), ([], "staged"))

    def test_attended_desktop_stage_opens_only_the_guest_window(self):
        plan = dict(self.plan(), action="stage", attendedDesktopStage=True, runnerVersion="fixture")
        child = Mock()
        child.poll.return_value = None
        with (patch.object(self.baselines, "operator_console", return_value=True),
              patch.object(baseline.subprocess, "Popen", return_value=child) as boot,
              patch.object(self.baselines, "cli", return_value="")):
            with self.baselines.running_guest(plan, "qk-stage-fixture"):
                argv = boot.call_args.args[0]
                self.assertNotIn("--no-graphics", argv)
                self.assertIn("--net-fd", argv)
                for flag in ("--no-clipboard", "--no-usb-accessories", "--no-audio"):
                    self.assertIn(flag, argv)
                self.assertFalse(any(word.startswith("--dir") for word in argv))
        with patch.object(self.baselines, "operator_console", return_value=False), patch.object(baseline.subprocess, "Popen") as boot:
            with self.assertRaisesRegex(ValueError, "operator-console"):
                with self.baselines.running_guest(plan, "qk-stage-fixture"):
                    self.fail("unattended guest opened")
            boot.assert_not_called()

    GRANTED = {"testConsole": "confirmed", "unlocked": "confirmed", "displayAwake": "confirmed",
               "accessibilityPreflight": "confirmed", "capturePreflight": "confirmed", "automationPreflight": "confirmed",
               "directCapture": "confirmed", "signingIdentity": "absent"}

    def attend(self, recipe, answers, clock, *, asked=True):
        from queuekeeper_mac_desktop import tart_desktop_service
        with patch.object(tart_desktop_service, "verify_guest", side_effect=answers) as verify, \
                patch.object(tart_desktop_service, "request_permissions", return_value=asked) as request, \
                patch.object(baseline.time, "monotonic", side_effect=clock), patch.object(baseline.time, "sleep"), \
                patch.object(self.baselines, "announce") as announced, \
                patch("sys.stderr", new_callable=io.StringIO) as printed:
            try: result = self.baselines.attended_desktop_status(recipe, Mock())
            except baseline.GuestPrerequisiteUnavailable as error: result = str(error)
        self.assertEqual(verify.call_count, len(clock) - 1)
        return result, request, [call.args[0] for call in announced.call_args_list], printed.getvalue()

    def test_attended_desktop_status_names_each_missing_step_and_asks_for_permissions_once(self):
        from queuekeeper_mac_desktop import tart_desktop_service
        recipe = profile("ui")
        out = {"testConsole": "unknown"}
        bare = {**self.GRANTED, "accessibilityPreflight": "refused", "capturePreflight": "refused", "automationPreflight": "unknown"}
        half = {**bare, "accessibilityPreflight": "confirmed"}
        result, request, said, printed = self.attend(recipe, [out, out, bare, bare, half, self.GRANTED],
                                                     [0, 1, 121, 130, 140, 430, 440])
        self.assertEqual(result, self.GRANTED)
        request.assert_called_once()
        self.assertEqual(len(said), 2)
        self.assertIn("sign in", said[0])
        self.assertIn("Screen Recording", said[1])
        # Each change is printed once, in the order it has to be done.
        self.assertEqual([line.count(";") for line in printed.splitlines()], [0, 2, 1])
        # A guest that could not ask is asked again.
        _, request, _, _ = self.attend(recipe, [bare, bare, self.GRANTED], [0, 1, 2, 3], asked=False)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(tart_desktop_service.scoped_diagnostics({**self.GRANTED, "rawSpeech": "synthetic secret"}), self.GRANTED)

    def test_nobody_has_to_answer_the_window_picker_question(self):
        from queuekeeper_mac_desktop import tart_desktop_service
        recipe = profile("ui")
        asked = {**self.GRANTED, "directCapture": "refused"}
        for answer in ("unknown", None):
            status = {**self.GRANTED, "directCapture": answer}
            self.assertIn("record its screen once", tart_desktop_service.missing(recipe, status)[0])
            self.assertNotIn("record", " ".join(tart_desktop_service.missing(recipe, {**status, "accessibilityPreflight": "refused"})))
        self.assertEqual(tart_desktop_service.missing(recipe, asked), [])
        result, _, said, printed = self.attend(recipe, [asked], [0, 1])
        self.assertEqual((result, said), (asked, []))
        self.assertIn("Nobody has to answer", printed)
        # The question stays open while something else is still missing.
        result, _, _, _ = self.attend(recipe, [{**asked, "signingIdentity": "unknown"}, {**asked, "directCapture": "unknown"}], [0, 1, 2])
        self.assertEqual(result, asked)
        self.assertEqual(tart_desktop_service.missing(recipe, self.GRANTED), [])
        self.assertEqual(tart_desktop_service.missing({**recipe, "guiGrants": []}, {**self.GRANTED, "directCapture": None}), [])

    def test_a_login_keychain_that_cannot_be_read_is_named_last(self):
        from queuekeeper_mac_desktop import tart_desktop_service
        recipe, locked = profile("ui"), {**self.GRANTED, "signingIdentity": "unknown"}
        result, _, _, printed = self.attend(recipe, [locked, self.GRANTED], [0, 1, 2])
        self.assertEqual(result, self.GRANTED)
        self.assertIn("login keychain cannot be read", printed)
        self.assertEqual(len(tart_desktop_service.missing(recipe, {**locked, "capturePreflight": "refused"})), 1)

    def test_attended_desktop_status_waits_for_books_and_returns_what_time_left_unknown(self):
        recipe = profile("books")
        ready = {**self.GRANTED, "booksAccountMenu": "sign-in-shown", "booksLibrary": "unknown"}
        closed = {**ready, "booksAccountMenu": "unknown"}
        result, _, _, printed = self.attend(recipe, [closed, ready], [0, 1, 2])
        self.assertEqual(result, ready)
        self.assertIn("open Books", printed)
        result, _, said, _ = self.attend(recipe, [closed, closed], [0, 899, 901])
        self.assertEqual((result, len(said)), (closed, 1))

    def test_a_silent_desktop_service_is_not_blamed_on_the_operator(self):
        from queuekeeper_mac_desktop import tart_desktop_service
        recipe = profile("ui")
        silent = tart_desktop_service.ServiceUnavailable("protected desktop service unavailable")
        result, _, _, _ = self.attend(recipe, [silent, silent, self.GRANTED], [0, 1, 2, 3])
        self.assertEqual(result, self.GRANTED)
        result, _, said, _ = self.attend(recipe, [silent] * 3, [0, 1, 121, 181])
        self.assertIn("did not answer; signing in does not change that", result)
        self.assertEqual(said, [])
        # One that answered before is given the whole wait: the guest may be restarting its login.
        result, _, _, _ = self.attend(recipe, [{"testConsole": "unknown"}, silent, silent], [0, 1, 500, 901])
        self.assertIn("stopped answering", result)
        # Speech is a courtesy: a Mac that cannot speak still runs the stage.
        with patch.object(baseline.subprocess, "run", side_effect=OSError("no speech")) as said:
            self.baselines.announce("fixture")
        self.assertEqual(said.call_args.args[0], ["/usr/bin/say", "fixture"])
        with patch.object(tart_desktop_service, "verify_guest", side_effect=ValueError("wrong answer")) as verify, \
                patch.object(baseline.time, "sleep"), self.assertRaisesRegex(ValueError, "wrong answer"):
            self.baselines.attended_desktop_status(recipe, Mock())
        verify.assert_called_once()

    def test_strict_import_refuses_reserved_native_admin_without_provenance(self):
        self.baselines.check_strict_import_admin(lambda *args: "absent")
        for result in ("present", "", "unknown"):
            with self.subTest(result=result), self.assertRaisesRegex(ValueError, "strict imports"):
                self.baselines.check_strict_import_admin(lambda *args: result)

    def test_rotation_receipt_is_bound_to_the_reviewed_installer_and_local_admin(self):
        guid = "11111111-1111-1111-1111-111111111111"
        binding = tart_bootstrap.rotation_generation("f" * 64)
        material = {tart_bootstrap.CLI_INSTALLER: {"sha256": "a" * 64},
                    tart_bootstrap.ROTATION_GENERATION: {"sha256": hashlib.sha256(binding).hexdigest(),
                                                         "size": len(binding)}}
        receipt = tart_bootstrap.ROTATION_RECEIPT
        directory = str(Path(receipt).parent)
        commands = {
            ("/bin/test", "!", "-L", directory): "",
            ("/bin/test", "!", "-L", receipt): "",
            ("/bin/test", "-d", directory): "",
            ("/bin/test", "-f", receipt): "",
            ("/usr/bin/stat", "-f", "%u:%g:%Lp", directory): "0:0:755",
            ("/usr/bin/stat", "-f", "%u:%g:%Lp:%l", receipt): "0:0:444:1",
            ("/usr/bin/dscl", ".", "-read", "/Users/qk-admin", "GeneratedUID"): "GeneratedUID: " + guid,
            ("/usr/bin/id", "-u", "qk-admin"): "501",
            ("/usr/bin/id", "-Gn", "qk-admin"): "staff admin",
            ("/bin/cat", receipt): "qk-admin-rotation-verified-v1\n" + "a" * 64 + "\n" + guid + "\n" + "f" * 64,
        }
        self.baselines.check_admin_rotation(lambda *args: commands[args], material)
        for command, bad in (
            (("/bin/cat", receipt), ""),
            (("/bin/cat", receipt), "qk-admin-rotation-verified-v1\n" + "b" * 64 + "\n" + guid + "\n" + "f" * 64),
            (("/bin/cat", receipt), "qk-admin-rotation-verified-v1\n" + "a" * 64 + "\n" + guid + "\n" + "e" * 64),
            (("/usr/bin/stat", "-f", "%u:%g:%Lp:%l", receipt), "502:20:444:1"),
            (("/usr/bin/stat", "-f", "%u:%g:%Lp", directory), "0:0:777"),
            (("/usr/bin/id", "-Gn", "qk-admin"), "staff"),
        ):
            with self.subTest(command=command, bad=bad):
                values = dict(commands)
                values[command] = bad
                with self.assertRaisesRegex(baseline.GuestPrerequisiteUnavailable, "rotation"):
                    self.baselines.check_admin_rotation(lambda *args: values[args], material)
        automatic = {**material, tart_bootstrap.AUTO_LOGIN_MARKER: tart_bootstrap.AUTO_LOGIN_EVIDENCE}
        status_command = ("/bin/sh", "-c", "LC_ALL=C /usr/sbin/sysadminctl -autologin status 2>&1")
        proof_command = ("/bin/cat", receipt)
        for status in ("Automatic login is OFF", "2026-01-02 03:04:05.123 sysadminctl[123:456] Automatic login is OFF."):
            confirmed = {**commands, proof_command: commands[proof_command] + "\n" + tart_bootstrap.AUTO_LOGIN_MARKER,
                         status_command: status}
            self.baselines.check_admin_rotation(lambda *args: confirmed[args], automatic)
        # Only a desktop guest may sign an account in by itself, and only its own test account.
        desktop = {**automatic, tart_bootstrap.DESKTOP_FIRST_BOOT: {}}
        for status, materials, allowed in (("Automatic login user: qk-test", desktop, True), ("Automatic login is OFF.", desktop, True),
                                           ("Automatic login user: qk-admin", desktop, False),
                                           ("Automatic login user: qk-test", automatic, False)):
            values = {**confirmed, status_command: status}
            with self.subTest(status=status, allowed=allowed):
                if allowed: self.baselines.check_admin_rotation(lambda *args: values[args], materials)
                else:
                    with self.assertRaises(baseline.GuestPrerequisiteUnavailable):
                        self.baselines.check_admin_rotation(lambda *args: values[args], materials)
        for status in ("Automatic login is ON", "", "unknown", "Automatic login is OFF\nerror"):
            rejected = {**confirmed, status_command: status}
            with self.assertRaisesRegex(baseline.GuestPrerequisiteUnavailable, "automatic-login"):
                self.baselines.check_admin_rotation(lambda *args: rejected[args], automatic)
        with self.assertRaisesRegex(baseline.GuestPrerequisiteUnavailable, "automatic-login"):
            self.baselines.check_admin_rotation(lambda *args: commands[args], automatic)
        def absent(*args):
            if args == ("/bin/cat", receipt): raise ValueError("absent")
            return commands[args]
        with self.assertRaisesRegex(baseline.GuestPrerequisiteUnavailable, "rotation"):
            self.baselines.check_admin_rotation(absent, material)

    def test_optional_copy_companion_is_reviewed_and_staged_only_for_native_setup(self):
        candidate, _ = self.provisioned_candidate()
        manifest = self.recipe_dir / (VM[1] + "-bootstrap.json")
        entries = json.loads(manifest.read_text())
        artifact = host_isolation.executable(self.home / tart_guest_copy.NAME, "#!/bin/sh\nexit 0\n")
        entries[tart_bootstrap.COPY_KEY] = {"path": str(artifact), "sha256": tart.digest(artifact),
                                             "sourceSha256": tart_guest_copy.source_digest()}
        manifest.write_text(json.dumps(entries))
        with patch.object(tart_guest_copy, "verify_executable"):
            plan = self.plan(template=candidate, bootstrap=True)
            self.assertEqual(plan["action"], "bootstrap")
            self.assertTrue(tart_bootstrap.COPY_FILES <= set(plan["artifacts"]))
            self.assertEqual(plan["copyCompanion"], {"sourceSha256": tart_guest_copy.source_digest(), "sha256": tart.digest(artifact)})
            self.assertTrue(tart_bootstrap.valid_public(plan["artifacts"]))
            historical = {key: value for key, value in plan["artifacts"].items() if key not in tart_bootstrap.COPY_FILES}
            self.assertTrue(tart_bootstrap.valid_public(historical))
            incomplete = dict(plan["artifacts"])
            del incomplete[tart_bootstrap.COPY_LAUNCHER]
            self.assertFalse(tart_bootstrap.valid_public(incomplete))
            approved = tart_bootstrap.approved(self.here, VM[1])
            with self.assertRaisesRegex(ValueError, "native CLI"):
                tart_bootstrap.public(approved)
            stage = tart_bootstrap.stage
            def tamper(artifacts, directory, **options):
                stage(artifacts, directory, **options)
                (directory / tart_bootstrap.COPY_LAUNCHER).write_text("changed optional copy launcher")
            with patch.object(self.baselines, "operator_console", return_value=True), \
                    patch.object(tart_bootstrap, "stage", side_effect=tamper), \
                    patch.object(self.baselines, "native_first_boot") as launch:
                with self.assertRaisesRegex(ValueError, "launcher changed"):
                    self.apply(template=candidate, bootstrap=True)
                launch.assert_not_called()
            self.assertFalse(self.baselines.bootstrap_path(candidate).exists())
            def first_boot(reviewed, name, directory):
                for filename in tart_bootstrap.COPY_FILES:
                    self.assertEqual(tart.digest(directory / filename), reviewed["artifacts"][filename]["sha256"])
                self.assertIn(tart.digest(artifact), (directory / tart_bootstrap.COPY_LAUNCHER).read_text())
                proof = json.loads((directory / tart_bootstrap.COPY_PROVENANCE).read_text())
                self.assertEqual(proof["sourceSha256"], tart_guest_copy.source_digest())
                self.assertEqual((directory / tart_bootstrap.COPY_BINARY).stat().st_mode & 0o777, 0o755)
                (self.baselines.vm(name) / "disk.img").write_text("synthetic attended copy-enabled setup")
            with patch.object(self.baselines, "operator_console", return_value=True), \
                    patch.object(self.baselines, "native_first_boot", side_effect=first_boot):
                self.assertEqual(self.apply(template=candidate, bootstrap=True)["action"], "attended")
            self.assertFalse(self.baselines.bootstrap_path(candidate).exists())
            self.assertEqual(self.plan(template=candidate, stage=True)["action"], "stage")
            entries[tart_bootstrap.COPY_KEY]["sourceSha256"] = "a" * 64
            manifest.write_text(json.dumps(entries))
            with self.assertRaises(ValueError):
                tart_bootstrap.approved(self.here, VM[1])

    def test_changed_cli_launcher_is_refused_before_native_boot(self):
        candidate, _ = self.provisioned_candidate()
        stage = tart_bootstrap.stage
        for expected, change in (("launcher changed", lambda path: path.write_text("changed")),
                                 ("launcher is not executable", lambda path: path.chmod(0o600))):
            def tamper(artifacts, directory, **options):
                stage(artifacts, directory, **options)
                change(directory / tart_bootstrap.CLI_LAUNCHER)

            with self.subTest(expected=expected), \
                    patch.object(self.baselines, "operator_console", return_value=True), \
                    patch.object(tart_bootstrap, "stage", side_effect=tamper), \
                    patch.object(self.baselines, "native_first_boot") as launch:
                with self.assertRaisesRegex(ValueError, expected):
                    self.apply(template=candidate, bootstrap=True)
                launch.assert_not_called()
                self.assertFalse(self.baselines.bootstrap_path(candidate).exists())
                self.assertFalse(self.registry.read()["baselineSetups"])
                self.assertFalse(self.registration().get("verifiedAt"))

    def test_native_boot_cancelled_before_guest_start_clears_setup_without_qualification(self):
        candidate, _ = self.provisioned_candidate()
        with patch.object(self.baselines, "operator_console", return_value=True), \
                patch.object(self.baselines, "native_first_boot", side_effect=ValueError("cancelled before boot")):
            with self.assertRaisesRegex(ValueError, "cancelled before boot"):
                self.apply(template=candidate, bootstrap=True)
        self.assertFalse(self.baselines.bootstrap_path(candidate).exists())
        self.assertFalse(self.registry.read()["baselineSetups"])
        self.assertEqual(host.environment_reservations(4), (set(), False))
        self.assertFalse(self.registration().get("verifiedAt"))
        self.assertEqual(self.plan(template=candidate, bootstrap=True)["action"], "bootstrap")

    @contextlib.contextmanager
    def helper(self, lines, outcome):
        """The native boot with only its Swift build and its helper process replaced."""
        def run(argv, **options):
            options["log_path"].write_text("\n".join(lines) + "\n")
            if isinstance(outcome, Exception): raise outcome
            return outcome
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(self.baselines, "operator_console", return_value=True), \
                patch.object(tart_first_boot, "built", return_value=contextlib.nullcontext(Path(folder) / "first-boot")), \
                patch.object(tart_first_boot.processes, "run", side_effect=run):
            yield

    def test_a_wait_for_a_person_that_ends_the_native_boot_releases_the_mac_and_says_why(self):
        candidate, _ = self.provisioned_candidate()
        stopped, asked = "qk-first-boot-interrupted-stopped-v1", "qk-first-boot-waiting-consent-v1"
        for outcome, limit in ((2, "nobody answered for 15 minutes"),
                               (baseline.processes.TimedOut("fixture"), "limit of 115 minutes")):
            with self.subTest(limit=limit), self.helper([asked, stopped], outcome), \
                    self.assertRaisesRegex(ValueError, limit + ".*macOS's permission question.*the VM is stopped"):
                self.apply(template=candidate, bootstrap=True)
            self.assertFalse(self.baselines.bootstrap_path(candidate).exists())
            self.assertFalse(self.registry.read()["baselineSetups"])
            self.assertEqual(host.environment_reservations(4), (set(), False))
        with self.helper([asked], 3), \
                self.assertRaisesRegex(baseline.GuestStopUncertain, "permission question.*reservation retained"):
            self.apply(template=candidate, bootstrap=True)
        self.assertEqual(host.environment_reservations(4), (set(range(4)), True))

    def test_a_vm_set_up_by_an_earlier_installer_stays_ready(self):
        with tempfile.TemporaryDirectory() as folder:
            window, script = Path(folder) / "main.swift", Path(folder) / tart_bootstrap.CLI_INSTALLER
            window.write_text(tart_first_boot.SOURCE.read_text() + "// an earlier window\n")
            script.write_text(tart_bootstrap.CLI_SOURCE.read_text() + "# an earlier installer\n")
            for name in (tart_bootstrap.ROTATION_SOURCE,):
                script.with_name(name).write_bytes(tart_bootstrap.CLI_SOURCE.with_name(name).read_bytes())
            with patch.object(tart_first_boot, "SOURCE", window), patch.object(tart_bootstrap, "CLI_SOURCE", script):
                candidate = self.set_up_desktop()
                recorded = tart_first_boot.source_digest()
        self.assertNotEqual(recorded, tart_first_boot.source_digest())
        event = self.baselines.managed_origin(candidate, VM[1])["freshProvisioning"]["events"][-1]
        self.assertEqual(event["firstBoot"], {"version": tart_first_boot.FIRST_BOOT_VERSION, "sourceSha256": recorded})
        current = tart_bootstrap.public(tart_bootstrap.approved(self.here, VM[1]), cli=True, desktop=True, generation=event["before"])
        self.assertNotEqual(event["materials"][tart_bootstrap.CLI_INSTALLER], current[tart_bootstrap.CLI_INSTALLER])
        # Neither changed source nor a missing license acceptance reaches a VM after its first boot.
        (self.recipe_dir / tart_bootstrap.LICENSES).unlink()
        self.update_service()
        with self.staging(): self.apply(template=candidate, stage=True)
        measure = lambda plan, recipe, name: {**self.probe(plan, recipe, name), "desktopProtocol": "desktop-v1-ui"}
        with patch.object(self.baselines, "probe", side_effect=measure): self.apply(template=candidate)
        self.assertEqual(self.plan(template=candidate)["action"], "ready")

    def test_the_manual_boot_says_how_long_it_can_hold_the_mac(self):
        candidate, _ = self.bootstrap_fixture()
        plan = self.plan(template=candidate, bootstrap=True)
        self.assertIn("holds the whole Mac", plan["reason"])
        self.assertIn("up to 60 minutes", plan["reason"])
        for outcome, words in ((baseline.processes.TimedOut("fixture"), "limit of 60 minutes while it waited for a person"),
                               (baseline.processes.Interrupted(2, "fixture"), "without successful shutdown")):
            with self.subTest(words=words), patch.object(self.baselines, "operator_console", return_value=True), \
                    patch.object(baseline.processes, "run", side_effect=outcome), \
                    patch("sys.stderr", new_callable=io.StringIO) as printed, self.assertRaisesRegex(ValueError, words):
                self.apply(template=candidate, bootstrap=True)
            self.assertIn(baseline.ATTENDED_WARNING, printed.getvalue())
            self.assertFalse(self.registry.read()["baselineSetups"])
            self.assertEqual(host.environment_reservations(4), (set(), False))

    def test_native_boot_uncertain_stop_retains_staging_and_admission_charge(self):
        candidate, _ = self.provisioned_candidate()
        with patch.object(self.baselines, "operator_console", return_value=True), \
                patch.object(self.baselines, "native_first_boot", side_effect=baseline.GuestStopUncertain("no stop marker")):
            with self.assertRaises(baseline.GuestStopUncertain):
                self.apply(template=candidate, bootstrap=True)
        self.assertTrue(self.baselines.bootstrap_path(candidate).exists())
        self.assertIn(candidate, self.registry.read()["baselineSetups"])
        self.assertEqual(host.environment_reservations(4), (set(range(4)), True))
        self.assertFalse(self.registration().get("verifiedAt"))
        self.assertIn("interrupted", self.plan(template=candidate, bootstrap=True)["reason"])

    def test_recovery_restart_fences_real_durable_charge_and_keeps_candidate(self):
        candidate, _ = self.provisioned_candidate()
        with patch.object(self.baselines, "operator_console", return_value=True), \
                patch.object(self.baselines, "native_first_boot", side_effect=baseline.GuestStopUncertain("no stop marker")):
            with self.assertRaises(baseline.GuestStopUncertain):
                self.apply(template=candidate, bootstrap=True)
        journal = self.registry.read()["baselineSetups"]
        self.assertEqual(host.environment_reservations(4), (set(range(4)), True))
        reading = {"state": "observed", "holders": [], "waiters": [], "checkpoints": [],
                   "limits": {"slotsMax": 4}, "unattributed": list(range(4))}
        request = {"version": 1, "parent": self.registry.parent, "sender": "OTHER",
                   "id": "a" * 32, "phase": "apply", "profile": VM[1], "logout": False,
                   "automatic": False, "retryAttended": False}
        entry = {"identity": "b" * 32, "pid": 1, "kind": "exclusive", "label": "Tart baseline " + VM[1],
                 "waited": 0, "commands": 1, "processes": 1, "spaces": 1}
        resources.append_log(dict(entry, event="admitted"))
        resources.append_log(dict(entry, event="recovered", byHand=True, unproven="unknown"))
        with self.assertRaisesRegex(ValueError, "no matching confirmed admission recovery"):
            farm_restart.recovered_setup(journal[candidate])
        # A later request that needed the slots frees them itself, and logs that instead of a census.
        time_now = resources.read_log([host.admission_directory() / resources.LOG])[0][-1]["time"]
        freed = dict(entry, event="reclaimed", process="ended", signaled=[], survived=[], replaced=[])
        for unproven in ({"process": "unknown"}, {"survived": [7]}, {"replaced": ["slot0"]}, {"unsignaled": "ps failed"},
                         {"identity": "c" * 32}):
            with self.subTest(unproven=unproven):
                resources.append_log(dict(freed, **unproven))
                with self.assertRaisesRegex(ValueError, "no matching confirmed admission recovery"):
                    farm_restart.recovered_setup(journal[candidate])
        for proven in (freed, dict(entry, event="recovered")):
            with self.subTest(proven=proven["event"]), patch.object(resources, "read_log", return_value=(
                    [dict(line, time=time_now) for line in (dict(entry, event="admitted"), proven)], 0)):
                farm_restart.recovered_setup(journal[candidate])
        resources.append_log(freed)
        def inventory(installation, *words, **kwargs):
            if words[0] == "list":
                return json.dumps([{"Source": "local", "Name": path.name} for path in self.baselines.vms.iterdir()])
            return self.cli(installation, *words, **kwargs)
        def proof(parent, profile):
            found = self.baselines.recovery_plan({"profile": profile}, before_restart=True)
            self.assertEqual(found["action"], "restart")
            return {"journalId": found["journalId"], "identity": found["restartIdentity"]}
        volume = {"uuid": "12345678-1234-1234-1234-123456789abc", "internal": True, "mount": "/System/Volumes/Data"}
        self.enterContext(patch.object(baseline, "volume_identity", return_value=volume))
        with patch.object(host, "output", return_value="fixture-boot"), \
                patch.object(host, "supervisor_alive", return_value=False), \
                patch.object(host, "admissions_now", return_value=reading), \
                patch.object(self.baselines, "cli", side_effect=inventory), \
                patch.object(farm_restart, "identity", return_value=self.registry.parent), \
                patch.object(farm_restart, "console", return_value={"login": 42, "user": "fixture"}), \
                patch.object(farm_restart, "checkout_root", return_value=self.base / "checkouts"), \
                patch.object(farm_restart, "setup_proof", side_effect=proof), \
                patch.object(farm_restart, "LIMIT", 0):
            with farm_restart.lock(self.here / "slot0"):
                with self.assertRaises(farm_restart.Waiting):
                    farm_restart.receiver(request)
            self.assertIsNone(farm_restart.read_journal())
            self.assertEqual(farm_restart.receiver(request)["status"], "requested")
            self.assertTrue(host.maintenance_pending())
            self.assertEqual(farm_restart.receiver(request)["status"], "requested")
            self.assertEqual(self.registry.read()["baselineSetups"], journal)
            self.assertTrue(self.baselines.bootstrap_path(candidate).exists())
            self.assertEqual(host.environment_reservations(4), (set(range(4)), True))
            with self.assertRaisesRegex(ValueError, "actual reboot"):
                farm_restart.receiver(dict(request, logout=True))
            with self.assertRaisesRegex(ValueError, "identity"):
                farm_restart.receiver(dict(request, parent="OTHER"))
        with patch.object(host, "output", return_value="new-boot"):
            recovery = {"profile": VM[1], "planId": None}
            plan = self.baselines.recover(recovery)
            self.assertEqual(plan["disposition"], "keep-candidate")
            self.assertEqual(self.baselines.recover(dict(recovery, planId=tart.plan_id(plan)))["action"], "ready")
        self.assertTrue(self.baselines.vm(candidate).is_dir())
        self.assertEqual(self.registry.read()["baselineRecoveries"][VM[1]],
                         {"journalId": tart.plan_id(journal[candidate]), "boot": "new-boot", "disposition": "keep-candidate"})
        self.assertTrue(host.maintenance_pending())
        self.assertEqual(host.environment_reservations(4), (set(), False))

    @contextlib.contextmanager
    def interrupted_first_boot(self):
        """A first boot that lost its supervisor on this boot. Only the search of this Mac's command lines is synthetic:
        it finds the PIDs in named. Open files, starts and signals are real."""
        candidate, _ = self.provisioned_candidate()
        with patch.object(self.baselines, "operator_console", return_value=True), \
                patch.object(self.baselines, "native_first_boot", side_effect=baseline.GuestStopUncertain("no stop marker")):
            with self.assertRaises(baseline.GuestStopUncertain):
                self.apply(template=candidate, bootstrap=True)
        named, actual = [], baseline.subprocess.run
        def run(command, **options):
            if command[0] == "pgrep":
                return SimpleNamespace(returncode=0 if named else 1, stdout="\n".join(map(str, named)), stderr="")
            return actual(command, **options)
        with patch.object(host, "output", return_value="fixture-boot"), \
                patch.object(baseline.subprocess, "run", side_effect=run), \
                patch.object(host, "supervisor_alive", return_value=False) as alive:
            yield candidate, named, alive

    @contextlib.contextmanager
    def holding(self, path):
        """A process that has path open. It is reaped as it ends, as launchd reaps a killed setup's."""
        with path.open("rb") as stream: holder = baseline.subprocess.Popen(["/bin/sleep", "120"], stdin=stream)
        reaper = threading.Thread(target=holder.wait)
        reaper.start()
        try: yield holder
        finally:
            holder.kill()
            reaper.join()

    def test_recovery_on_the_same_boot_stops_only_what_the_setup_left(self):
        request = {"profile": VM[1], "planId": None}
        with self.interrupted_first_boot() as (candidate, named, alive):
            def pending(reason):
                plan = self.baselines.recover(request)
                self.assertEqual(plan["action"], "pending")
                self.assertIn(reason, plan["reason"])
                self.assertIn("plan again", plan["reason"])
                self.assertNotIn("restart", plan["reason"])
                self.assertEqual(self.baselines.recover(dict(request, planId=tart.plan_id(plan))), plan)
                self.assertEqual(host.environment_reservations(4), (set(range(4)), True))
            for state, reason in ((True, "PID 1, still runs; let it finish"), (None, "cannot be read")):
                alive.return_value = state
                pending(reason)
            alive.return_value = False
            disk = self.baselines.vm(candidate) / "disk.img"
            staged = next(self.baselines.bootstrap_path(candidate).iterdir())
            for held in (disk, staged):
                with self.subTest(held=held.name), self.holding(held) as other:
                    pending(f"PID {other.pid} (/bin/sleep) uses its VM and is not part of the setup")
                    self.assertIsNone(other.poll())
            with self.holding(self.recipe_file) as other:
                named.append(other.pid)
                pending(f"PID {other.pid} (/bin/sleep)")
                named.clear()
            with patch.object(baseline, "GUEST_SERVICES", "/bin/sleep"), self.holding(disk) as guest:
                plan = self.baselines.recover(request)
                self.assertEqual((plan["action"], [entry["pid"] for entry in plan["stop"]]), ("recover", [guest.pid]))
                self.assertIsNone(guest.poll(), "a plan stops nothing")
                with patch.object(self.baselines, "users", return_value={}), self.assertRaisesRegex(ValueError, "plan changed"):
                    self.baselines.recover(dict(request, planId=tart.plan_id(plan)))
                self.assertIsNone(guest.poll())
                settled = self.baselines.recover(dict(request, planId=tart.plan_id(plan)))
                self.assertIsNotNone(guest.poll())
        self.assertEqual(settled["action"], "ready")
        self.assertIn("--delete-candidate " + candidate, settled["reason"])
        self.assertEqual(host.environment_reservations(4), (set(), False))
        self.assertTrue(self.baselines.vm(candidate).is_dir())
        self.assertFalse(self.baselines.bootstrap_path(candidate).exists())

    def test_recovery_asks_for_a_restart_only_when_a_leftover_cannot_be_stopped(self):
        request = {"profile": VM[1], "planId": None}
        with self.interrupted_first_boot() as (candidate, _, _), \
                patch.object(baseline, "GUEST_SERVICES", "/bin/sleep"), patch.object(baseline, "LEFTOVER_WAIT", 0.1), \
                self.holding(self.baselines.vm(candidate) / "disk.img") as guest:
            plan = self.baselines.recover(request)
            with patch.object(baseline.os, "kill") as kill, self.assertRaisesRegex(ValueError, f"PID {guest.pid} could not be stopped.*restart that Mac"):
                self.baselines.recover(dict(request, planId=tart.plan_id(plan)))
            self.assertEqual([call.args[1] for call in kill.call_args_list if call.args[1]], [baseline.signal.SIGTERM, baseline.signal.SIGKILL])
        self.assertEqual(host.environment_reservations(4), (set(range(4)), True))

    def test_a_process_that_took_a_leftovers_pid_is_not_signaled(self):
        with self.holding(self.recipe_file) as other:
            self.baselines.stop_leftovers([{"pid": other.pid, "start": "an earlier start", "program": "/bin/sleep"}])
            self.assertIsNone(other.poll())

    def test_a_setup_program_is_the_guests_service_tart_or_the_first_boot_window(self):
        for program, expected in ((baseline.GUEST_SERVICES + "Versions/A/XPCServices/com.apple.Virtualization.VirtualMachine.xpc/x", True),
                                  ("/private/var/folders/x/T/qk-first-boot-abc/first-boot", True), (self.installation["executable"], True),
                                  ("/usr/bin/hdiutil", False), ("/tmp/first-boot", False)):
            with self.subTest(program=program): self.assertEqual(self.baselines.setup_program(program), expected)

    def deletion(self, candidate, plan=None):
        return self.baselines.delete_candidate({"profile": VM[1], "template": candidate, "planId": plan and tart.plan_id(plan)})

    def test_deleting_a_candidate_takes_its_reviewed_files_and_nothing_else(self):
        request = {"profile": VM[1], "planId": None}
        with self.interrupted_first_boot() as (candidate, _, _):
            self.assertIn("unresolved", self.deletion(candidate)["reason"])
            self.baselines.recover(dict(request, planId=tart.plan_id(self.baselines.recover(request))))
            passwords = [tart_bootstrap.desktop_password_path(self.here, candidate, admin=admin) for admin in (False, True)]
            for file in passwords: file.write_text("synthetic")
            with self.holding(self.baselines.vm(candidate) / "disk.img") as other:
                self.assertIn(f"PID {other.pid}", self.deletion(candidate)["reason"])
            plan = self.deletion(candidate)
            self.assertEqual((plan["action"], plan["resource"]), ("delete", candidate))
            self.assertTrue(self.baselines.vm(candidate).is_dir(), "a plan deletes nothing")
            (self.baselines.vm(candidate) / "disk.img").write_text("changed since the review")
            with self.assertRaisesRegex(ValueError, "plan changed"): self.deletion(candidate, plan)
            self.assertTrue(self.baselines.vm(candidate).is_dir())
            plan = self.deletion(candidate)
            self.deletable = candidate
            # An interruption after the VM went leaves the record, so the rest can be planned again.
            with patch.object(self.baselines, "remove_bootstrap"), patch.object(Path, "unlink", side_effect=OSError("cut off")):
                with self.assertRaises(OSError): self.deletion(candidate, plan)
            self.assertFalse(self.baselines.vm(candidate).exists())
            rest = self.deletion(candidate)
            self.assertEqual((rest["action"], "generation" in rest), ("delete", False))
            self.assertEqual(self.deletion(candidate, rest)["action"], "ready")
        for file in (*passwords, self.baselines.origin_path(candidate)): self.assertFalse(file.exists())
        self.assertTrue(self.template.is_dir())
        self.assertTrue(self.recipe_file.is_file())

    def test_a_vm_in_use_or_not_made_here_is_never_deleted(self):
        self.assertIn("named qk-base-", self.deletion(self.template.name)["reason"])
        stranger = self.vm("qk-base-stranger").name
        self.assertIn("no private record", self.deletion(stranger)["reason"])
        candidate, _ = self.provisioned_candidate()
        data = self.registry.read()
        for change, reason in (({"registrations": [{"provider": "tart", "source": candidate, "verifiedAt": 1, "leases": {}}]}, "runs tests from this VM"),
                               ({"attempts": {"a": {"state": "running"}}}, "is unfinished")):
            with self.subTest(reason=reason), patch.object(self.registry, "read", return_value={**data, **change}):
                plan = self.deletion(candidate)
                self.assertEqual(plan["action"], "pending")
                self.assertIn(reason, plan["reason"])
        for name in (self.template.name, stranger, candidate): self.assertTrue(self.baselines.vm(name).is_dir())

    def test_an_interrupted_stage_is_recorded_unapproved_and_an_interrupted_first_boot_is_not(self):
        candidate, _ = self.provisioned_candidate()
        def boot(plan, name, directory):
            (self.baselines.vm(name) / "disk.img").write_text("synthetic first boot")
        with patch.object(self.baselines, "operator_console", return_value=True), \
                patch.object(self.baselines, "native_first_boot", side_effect=boot):
            self.assertEqual(self.apply(template=candidate, bootstrap=True)["action"], "attended")
        booted = self.baselines.managed_origin(candidate, VM[1])

        def interrupt(change):
            @contextlib.contextmanager
            def running(plan, name):
                if change: (self.baselines.vm(name) / "disk.img").write_text(change)
                raise baseline.GuestStopUncertain("synthetic crash")
                yield
            with patch.object(self.baselines, "running_guest", side_effect=running), \
                    self.assertRaises(baseline.GuestStopUncertain):
                self.apply(template=candidate, stage=True)
            self.assertIn(candidate, self.registry.read()["baselineSetups"])

        def recover():
            request = {"profile": VM[1], "planId": None}
            with patch.object(host, "output", return_value="new-boot"):
                plan = self.baselines.recover(request)
                self.assertEqual(self.baselines.recover(dict(request, planId=tart.plan_id(plan)))["action"], "ready")
            self.assertEqual(host.environment_reservations(4), (set(), False))
            return plan

        # A stage that never changed the disk leaves the history as it was.
        interrupt(None)
        recover()
        self.assertEqual(self.baselines.managed_origin(candidate, VM[1]), booted)

        interrupt("synthetic interrupted stage")
        plan = recover()
        self.assertEqual(plan["interruptedStage"], booted["freshProvisioning"]["events"][-1]["after"])
        self.assertIn("approving nothing", plan["reason"])
        origin = self.baselines.managed_origin(candidate, VM[1])
        event = origin["freshProvisioning"]["events"][-1]
        identity = self.baselines.inspect(self.installation, candidate)
        self.assertEqual(event, {"phase": "stage-interrupted", "before": plan["interruptedStage"], "after": identity})
        self.assertEqual(self.plan(template=candidate, stage=True)["action"], "stage")
        with self.assertRaisesRegex(ValueError, "history"):
            tart_provisioning.verify(origin, self.registry.parent, self.recipe, self.installation, identity, staged=True)
        self.assertNotEqual(self.plan(template=candidate)["action"], "qualify")
        # A change after the recovery is still refused.
        (self.baselines.vm(candidate) / "disk.img").write_text("later drift")
        self.assertIn("history", self.plan(template=candidate, stage=True)["reason"])

    def test_recovery_adds_no_event_without_the_stages_own_starting_point(self):
        candidate, _ = self.provisioned_candidate()
        origin = self.baselines.read_origin(candidate)
        last = origin["freshProvisioning"]["events"][-1]["after"]
        self.assertEqual(self.baselines.interrupted_stage(candidate, {"stagedFrom": last}), origin)
        for item in ({}, {"stagedFrom": None}, {"stagedFrom": "a" * 64}, {"bootstrapDirectory": [1, 2]}):
            with self.subTest(item=item): self.assertIsNone(self.baselines.interrupted_stage(candidate, item))
        self.baselines.replace_origin(candidate, {key: value for key, value in origin.items() if key != "volume"})
        self.assertIsNone(self.baselines.interrupted_stage(candidate, {"stagedFrom": last}))

    def test_legacy_recovery_quarantines_candidate_and_staging_without_touching_them(self):
        candidate, _ = self.provisioned_candidate()
        with patch.object(self.baselines, "operator_console", return_value=True), \
                patch.object(self.baselines, "native_first_boot", side_effect=baseline.GuestStopUncertain("no stop marker")):
            with self.assertRaises(baseline.GuestStopUncertain):
                self.apply(template=candidate, bootstrap=True)
        path, stage, origin_path = self.baselines.vm(candidate), self.baselines.bootstrap_path(candidate), self.baselines.origin_path(candidate)
        # Model a kernel device-number change on reboot while the underlying objects remain.
        earlier_device = path.stat().st_dev + 1
        with self.registry._changing() as data:
            item = data["baselineSetups"][candidate]
            item["identity"][0] = earlier_device
            item["bootstrapDirectory"][0] = earlier_device
        origin = json.loads(origin_path.read_text())
        origin["directory"][0] = earlier_device
        del origin["volume"]  # A record made before volumes were kept.
        self.baselines.replace_origin(candidate, origin)
        original = self.registry.read()["baselineSetups"][candidate]
        journal_id = tart.plan_id(original)
        farm_restart.record({"id": "a" * 32, "state": "requested", "sender": "OTHER", "parent": self.registry.parent,
                             "profile": VM[1], "setup": journal_id, "boot": "fixture-boot", "logout": False,
                             "requestedAt": time.time(), "uid": os.getuid(),
                             "account": farm_restart.pwd.getpwuid(os.getuid()).pw_name})
        volume = {"uuid": "12345678-1234-1234-1234-123456789abc", "internal": True, "mount": "/System/Volumes/Data"}
        def inventory(installation, *words, **kwargs):
            if words[0] == "list":
                return json.dumps([{"Source": "local", "Name": p.name} for p in self.baselines.vms.iterdir()])
            return self.cli(installation, *words, **kwargs)
        request = {"profile": VM[1], "planId": None, "quarantine": True}
        before = {p: (p.stat().st_ino, p.stat().st_mtime_ns) for p in (path, stage, origin_path)}
        reading = {"state": "observed", "holders": [], "waiters": [], "checkpoints": [],
                   "limits": {"slotsMax": 4}, "unattributed": []}
        with patch.object(host, "output", return_value="new-boot"), \
                patch.object(host, "admissions_now", return_value=reading) as admissions, \
                patch.object(baseline, "volume_identity", return_value=volume) as disk, \
                patch.object(self.baselines, "cli", side_effect=inventory):
            disk.return_value = dict(volume, internal=False)
            with self.assertRaisesRegex(ValueError, "current internal Data volume"):
                self.baselines.recover(request)
            disk.return_value = volume
            admissions.return_value = dict(reading, unattributed=[5])
            with self.assertRaisesRegex(ValueError, "exact charge"):
                self.baselines.recover(request)
            admissions.return_value = reading
            plan = self.baselines.recover(request)
            self.assertEqual(plan["disposition"], "quarantine-candidate")
            self.assertEqual(host.environment_reservations(4), (set(range(4)), True))
            self.assertEqual(self.baselines.recover(dict(request, planId=tart.plan_id(plan)))["action"], "ready")
            self.assertEqual({p: (p.stat().st_ino, p.stat().st_mtime_ns) for p in before}, before)
            self.assertEqual(json.loads(origin_path.read_text()), origin)
            self.assertEqual(host.environment_reservations(4), (set(), False))
            self.assertEqual(self.registry.read()["baselineQuarantines"][candidate]["journalId"], journal_id)
            self.assertIsNone(self.baselines.managed_origin(candidate, VM[1]))
            self.assertIn("quarantined", self.baselines.plan(dict(self.request, template=candidate))["reason"])
            farm_restart.check_return({"parent": self.registry.parent}, farm_restart.read_journal(),
                                      "new-boot", {"login": "new-login"})

            # The owner may delete what was set aside, once the restart is verified and only while it is the same VM.
            self.assertIn("not verified yet", self.deletion(candidate)["reason"])
            farm_restart.record(dict(farm_restart.read_journal(), state="complete"))
            origin_path.write_text(json.dumps(dict(origin, recipeId="another")))
            self.assertIn("not the one that was quarantined", self.deletion(candidate)["reason"])
            origin_path.write_text(json.dumps(origin))
            plan = self.deletion(candidate)
            self.assertEqual(plan["action"], "delete")
            self.assertIn("kept as evidence of an interrupted setup", plan["reason"])
            self.deletable = candidate
            self.assertEqual(self.deletion(candidate, plan)["action"], "ready")
            for gone in (path, stage, origin_path): self.assertFalse(gone.exists())
            self.assertEqual(self.registry.read()["baselineQuarantines"], {})

    def test_stable_restart_proof_recovers_across_device_number_change(self):
        candidate, _ = self.provisioned_candidate()
        with patch.object(self.baselines, "operator_console", return_value=True), \
                patch.object(self.baselines, "native_first_boot", side_effect=baseline.GuestStopUncertain("no stop marker")):
            with self.assertRaises(baseline.GuestStopUncertain):
                self.apply(template=candidate, bootstrap=True)
        path, stage, origin_path = self.baselines.vm(candidate), self.baselines.bootstrap_path(candidate), self.baselines.origin_path(candidate)
        earlier_device = path.stat().st_dev + 1
        with self.registry._changing() as data:
            item = data["baselineSetups"][candidate]
            item["identity"][0] = earlier_device
            item["bootstrapDirectory"][0] = earlier_device
        origin = json.loads(origin_path.read_text())
        origin["directory"][0] = earlier_device
        del origin["volume"]  # A record made before volumes were kept.
        self.baselines.replace_origin(candidate, origin)
        item = self.registry.read()["baselineSetups"][candidate]
        volume = {"uuid": "12345678-1234-1234-1234-123456789abc", "internal": True, "mount": "/System/Volumes/Data"}
        with patch.object(baseline, "volume_identity", return_value=volume) as identity:
            proof = self.baselines.restart_evidence(candidate, staging=True)
            for key in ("candidate", "origin", "staging"):
                proof[key]["device"] = earlier_device
            farm_restart.record({"id": "a" * 32, "state": "requested", "sender": "OTHER", "parent": self.registry.parent,
                                 "profile": VM[1], "setup": tart.plan_id(item), "setupIdentity": proof,
                                 "boot": "fixture-boot", "logout": False, "requestedAt": time.time(), "uid": os.getuid(),
                             "account": farm_restart.pwd.getpwuid(os.getuid()).pw_name})
            request = {"profile": VM[1], "planId": None}
            with patch.object(host, "output", return_value="new-boot"):
                identity.return_value = dict(volume, uuid="00000000-0000-0000-0000-000000000000")
                with self.assertRaisesRegex(ValueError, "stable APFS recovery proof"):
                    self.baselines.recover(request)
                self.assertEqual(host.environment_reservations(4), (set(range(4)), True))
                identity.return_value = volume
                plan = self.baselines.recover(request)
                self.assertEqual(plan["disposition"], "keep-candidate")
                self.assertEqual(self.baselines.recover(dict(request, planId=tart.plan_id(plan)))["action"], "ready")
            self.assertEqual(self.baselines.managed_origin(candidate, VM[1]), origin)
            self.assertFalse(stage.exists())
            self.assertTrue(path.is_dir())

    def restart(self, *, volume=VOLUME):
        """Another command after a restart that gave every file here a new device number."""
        self.renumbered = getattr(self, "renumbered", 0) + 1
        self.disk.return_value = volume
        self.baselines.volumes.clear()
        if self.renumbered > 1: return
        real_stat, real_lstat = Path.stat, Path.lstat
        def moved(found):
            if not str(found[0]).startswith(str(self.baselines.storage)): return found[1]
            fields = {name: getattr(found[1], name) for name in dir(found[1]) if name.startswith("st_")}
            return SimpleNamespace(**{**fields, "st_dev": found[1].st_dev + self.renumbered})
        self.enterContext(patch.object(Path, "stat", lambda path, **kwargs: moved((path, real_stat(path, **kwargs)))))
        self.enterContext(patch.object(Path, "lstat", lambda path: moved((path, real_lstat(path)))))

    def older_record(self, candidate):
        """The record and history an earlier Queuekeeper would have made of this restored candidate."""
        origin = self.baselines.read_origin(candidate)
        del origin["volume"]
        files = baseline.vm_files(self.baselines.vm(candidate))
        origin["freshProvisioning"]["events"][0]["after"] = baseline.fingerprint(files, origin["directory"][0])
        self.baselines.replace_origin(candidate, origin)
        return origin

    def test_a_recorded_candidate_keeps_its_generation_across_restarts(self):
        candidate, before = self.provisioned_candidate()
        self.assertEqual(self.baselines.read_origin(candidate)["volume"], VOLUME["uuid"])
        for _ in range(2):
            self.restart()
            after = self.plan(template=candidate, bootstrap=True)
            self.assertEqual((after["action"], after["baselineId"]), ("bootstrap", before["baselineId"]))
        self.restart(volume=dict(VOLUME, uuid="00000000-0000-0000-0000-000000000000"))
        self.assertIsNone(self.baselines.managed_origin(candidate, VM[1]))
        self.assertEqual(self.plan(template=candidate, bootstrap=True)["action"], "pending")

    def test_an_unreadable_volume_does_not_confirm_a_recorded_candidate(self):
        candidate, _ = self.provisioned_candidate()
        self.baselines.volumes.clear()
        self.disk.side_effect = ValueError("cannot establish the APFS volume identity")
        self.assertIsNone(self.baselines.managed_origin(candidate, VM[1]))

    def test_an_imported_template_stays_qualified_across_a_restart(self):
        self.assertEqual(self.apply()["action"], "ready")
        self.assertEqual(self.plan()["action"], "ready")
        self.restart()
        self.assertEqual(self.plan()["action"], "ready")
        (self.template / "disk.img").write_text("changed")
        self.assertIn("baseline drift", self.plan()["reason"])

    def test_an_earlier_qualification_of_an_imported_template_stays_valid_until_a_restart(self):
        self.apply()
        files = baseline.vm_files(self.template)
        with self.registry._changing() as data:
            self.registry.find(data, VM)["baselineId"] = baseline.fingerprint(files, files[0][1])
        self.assertEqual(self.plan()["action"], "ready")
        self.restart()
        self.assertIn("baseline drift", self.plan()["reason"])

    def test_an_older_record_refuses_a_new_device_number_until_its_identity_is_confirmed(self):
        candidate, _ = self.provisioned_candidate()
        origin = self.older_record(candidate)
        generation = origin["freshProvisioning"]["events"][0]["after"]
        self.assertEqual(self.plan(template=candidate, bootstrap=True)["baselineId"], generation)
        self.restart()
        refused = self.plan(template=candidate, bootstrap=True)
        self.assertEqual(refused["action"], "pending")
        self.assertIn("--confirm-identity " + candidate, refused["reason"])

        request = {"profile": VM[1], "template": candidate, "planId": None}
        plan = self.baselines.confirm_identity(request)
        self.assertEqual((plan["action"], plan["baselineId"]), ("confirm", generation))
        self.assertEqual(self.baselines.read_origin(candidate), origin)  # Reviewing changes nothing.
        with self.assertRaisesRegex(ValueError, "plan changed"):
            self.baselines.confirm_identity(dict(request, planId="a" * 64))
        self.assertEqual(self.baselines.confirm_identity(dict(request, planId=tart.plan_id(plan)))["action"], "ready")
        self.assertEqual(self.baselines.read_origin(candidate),
                         {**origin, "volume": VOLUME["uuid"], "device": origin["directory"][0]})
        self.restart()
        after = self.plan(template=candidate, bootstrap=True)
        self.assertEqual((after["action"], after["baselineId"]), ("bootstrap", generation))
        self.assertEqual(self.baselines.confirm_identity(request)["action"], "ready")

    def test_identity_confirmation_refuses_anything_but_the_recorded_files(self):
        candidate, _ = self.provisioned_candidate()
        origin = self.older_record(candidate)
        self.restart()
        request = {"profile": VM[1], "template": candidate, "planId": None}
        def refused(reason):
            found = self.baselines.confirm_identity(request)
            self.assertEqual(found["action"], "pending")
            self.assertIn(reason, found["reason"])
        disk = self.baselines.vm(candidate) / "disk.img"
        kept = disk.read_text()
        disk.write_text("x" * len(kept))
        refused("differs from its record")
        disk.write_text(kept)
        self.baselines.replace_origin(candidate, dict(origin, directory=[origin["directory"][0], origin["directory"][1] + 1]))
        refused("differs from its record")
        self.baselines.replace_origin(candidate, {key: value for key, value in origin.items() if key != "freshProvisioning"})
        refused("no fingerprint")
        self.baselines.replace_origin(candidate, origin)
        self.baselines.volumes.clear()
        self.disk.side_effect = ValueError("cannot establish the APFS volume identity")
        refused("cannot establish")
        self.disk.side_effect = None
        self.baselines.volumes.clear()
        reviewed = self.baselines.confirm_identity(request)
        self.assertEqual(reviewed["action"], "confirm")
        disk.write_text("changed after review")
        with self.assertRaisesRegex(ValueError, "plan changed"):
            self.baselines.confirm_identity(dict(request, planId=tart.plan_id(reviewed)))
        self.assertEqual(self.baselines.read_origin(candidate), origin)

    def test_ordinary_preparation_records_the_volume_of_an_older_record(self):
        candidate, _ = self.provisioned_candidate()
        origin = self.older_record(candidate)
        self.baselines.write_origin(candidate, origin)
        self.assertEqual(self.baselines.read_origin(candidate),
                         {**origin, "volume": VOLUME["uuid"], "device": origin["directory"][0]})
        self.assertEqual(self.plan(template=candidate, bootstrap=True)["action"], "bootstrap")

    def test_a_request_about_one_candidate_reaches_the_receiving_mac_as_its_own(self):
        for option, key in (("--confirm-identity", "confirm"), ("--delete-candidate", "delete")):
            words = ["vm", "setup", VM[1], "--host", "here", option, "qk-base-candidate", "--plan"]
            for ssh in (None, "worker"):
                mac = {"name": "here", "id": self.registry.parent, "ssh": ssh}
                with self.subTest(option=option, ssh=ssh), patch.object(farm, "environment_parent", return_value=mac), \
                        patch.object(remote, "toolkit_qk", return_value=0) as sent, \
                        patch.object(farm_vm.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as launch:
                    self.assertEqual(farm.main(words), 0)
                    if ssh: self.assertEqual(sent.call_args.args[1][-3:], [option, "qk-base-candidate", "--plan"])
                    else:
                        request = json.loads(launch.call_args.args[0][-1])
                        self.assertEqual((request["template"], {name for name in ("confirm", "delete") if request.get(name)}),
                                         ("qk-base-candidate", {key}))

    def test_local_attended_apply_supervises_provider_instead_of_killing_it_on_interrupt(self):
        mac = {"name": "here", "id": self.registry.parent, "ssh": None}
        with patch.object(farm, "environment_parent", return_value=mac), \
                patch.object(farm_vm.checkout, "python_path", return_value="fixture-toolkit"), \
                patch.object(farm_vm.processes, "supervise", return_value=0) as launch, \
                patch.object(farm_vm.subprocess, "run", side_effect=AssertionError("unsupervised provider")):
            self.assertEqual(farm.main(["vm", "setup", VM[1], "--host", "here",
                                        "--prepare-bootstrap", "candidate", "--apply", "a" * 64]), 0)
        request = json.loads(launch.call_args.args[0][-1])
        self.assertTrue(request["bootstrap"])
        self.assertEqual(request["planId"], "a" * 64)
        self.assertEqual(launch.call_args.kwargs["timeout"], 10800)
        self.assertEqual(launch.call_args.kwargs["kill_after"], baseline.processes.FOREGROUND_KILL_AFTER)
        self.assertGreater(launch.call_args.kwargs["kill_after"], 60)

    def test_stage_runner_missing_agent_and_uncertain_stop(self):
        candidate = self.apply(prepare=True)["candidate"]
        artifact = self.recipe_dir / tart_runner.RUNNER_VERSION
        artifact.write_bytes(b"synthetic runner")
        self.recipe.update(template=candidate, runnerVersion=tart_runner.RUNNER_VERSION, runnerPath=tart_runner.GUEST_PATH,
                           runnerSha256=tart.digest(artifact))
        self.approve()
        with patch.object(self.baselines, "running_guest", side_effect=baseline.GuestAgentUnavailable("missing agent")):
            self.assertIn("--prepare-bootstrap", self.apply(template=candidate, stage=True)["reason"])
        self.assertFalse(self.registry.read()["baselineSetups"])
        with patch.object(self.baselines, "running_guest", side_effect=baseline.GuestStopUncertain("uncertain stop")):
            with self.assertRaises(baseline.GuestStopUncertain):
                self.apply(template=candidate, stage=True)
        self.assertIn(candidate, self.registry.read()["baselineSetups"])
        self.assertIn("interrupted", self.plan(template=candidate, stage=True)["reason"])

    def test_boot_without_agent_stops_candidate_without_connected_fallback(self):
        plan = self.plan()
        child = Mock()
        child.poll.return_value = None
        def guest(installation, *words, **kwargs):
            if words[0] == "stop": return ""
            self.assertEqual(words, ("exec", "qk-base-fake", "/usr/bin/true"))
            raise ValueError("agent unavailable")
        with patch.object(baseline.subprocess, "Popen", return_value=child) as boot, \
                patch.object(self.baselines, "cli", side_effect=guest) as call, \
                patch.object(baseline.time, "monotonic", side_effect=[0, 181]):
            with self.assertRaises(baseline.GuestAgentUnavailable):
                with self.baselines.running_guest(plan, "qk-base-fake"): self.fail("unexpected agent")
        self.assertIn("--net-fd", boot.call_args.args[0])
        self.assertNotIn("--net-softnet", boot.call_args.args[0])
        self.assertEqual(call.call_args.args[1:], ("stop", "qk-base-fake"))
        child.wait.assert_called_once_with(timeout=60)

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

    def test_a_failed_setup_gives_the_mac_back_unless_the_journal_still_charges_it(self):
        plan_id = tart.plan_id(self.plan())
        changed = dict(self.plan(), baselineId="changed")
        with patch.object(self.baselines, "plan", side_effect=[self.plan(), changed]), \
                self.assertRaisesRegex(ValueError, "changed before application"):
            self.baselines.apply(self.request, plan_id)
        self.probes.side_effect = ValueError("failed guest probe")
        with self.assertRaisesRegex(ValueError, "failed guest probe"): self.apply()
        self.assertFalse(self.registry.read().get("baselineSetups"))
        self.assertEqual(self.endings, ["released", "released"])
        self.probes.side_effect = baseline.GuestStopUncertain("may still be running")
        with self.assertRaises(baseline.GuestStopUncertain): self.apply()
        self.assertTrue(self.registry.read()["baselineSetups"])
        self.assertEqual(self.endings[2:], ["uncertain"])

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

    def test_recover_known_probe_without_touching_original(self):
        def interrupted(installation, *words, **kwargs):
            if words[0] == "delete": raise ValueError("interrupted cleanup")
            return self.cli(installation, *words, **kwargs)
        with patch.object(self.baselines, "cli", side_effect=interrupted):
            with self.assertRaisesRegex(ValueError, "interrupted cleanup"): self.apply()
        journal = self.registry.read()["baselineSetups"]
        [name] = journal
        self.assertIsNotNone(journal[name]["identity"])
        request = {"profile": VM[1], "planId": None}
        with patch.object(host, "output", return_value="fixture-boot"), \
                patch.object(host, "supervisor_alive", return_value=True) as alive:
            self.assertEqual(self.baselines.recover(request)["action"], "pending")
            alive.return_value = False
            plan = self.baselines.recover(request)
            self.assertEqual((plan["action"], plan["disposition"], plan.get("stop")), ("recover", "delete-probe", None))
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

    def setup_plan(self, **changes):
        """The reviewed plan as the journal sees it, with the registration's present revision."""
        plan = dict(self.plan(), registrationRevision=self.registration()["revision"])
        return dict(plan, **changes)

    def reserve(self, plan, name="qk-probe-fixture"):
        self.baselines.record(plan, SimpleNamespace(maximum=4, model=True), name)

    def assert_unreserved(self, plan, message, name="qk-probe-fixture"):
        marker = self.here / host.BASELINE_SETUP_MARKER
        before = self.registry.path.read_bytes(), marker.exists()
        with self.assertRaisesRegex(ValueError, message): self.reserve(plan, name)
        self.assertEqual((self.registry.path.read_bytes(), marker.exists()), before)

    def test_setup_reservation_refuses_changed_state_without_writing(self):
        plan = self.setup_plan()
        self.assert_unreserved(dict(plan, registrationRevision=plan["registrationRevision"] + 1), "registration changed")
        self.assert_unreserved(dict(plan, registrationRevision=None), "registration changed")
        self.assert_unreserved(dict(plan, cost=dict(plan["cost"], diskGiB=plan["cost"]["diskGiB"] + 1)),
                               "budget changed")
        budget = dict(BUDGET, memoryGiB=1)
        (self.here / host.ENVIRONMENT_LIMITS).write_text(json.dumps(budget))
        self.assert_unreserved(plan, "exceeds the Mac's environment memory budget")

    def test_setup_reservation_refuses_leases_replacement_and_a_ready_candidate(self):
        self.apply()
        plan = self.setup_plan()
        ready = self.registry.path.read_bytes()
        with self.registry._changing() as data:
            item = self.registry.find(data, VM)
            item.update(leases={"a" * 32: "active"}, leaseCosts={"a" * 32: plan["cost"]})
        self.assert_unreserved(plan, "registration changed")
        self.registry.path.write_bytes(ready)
        with self.registry._changing() as data:
            self.registry.find(data, VM).update(ownership="managed", doctorReplacement={
                "nonce": "b" * 32, "recipe": "c" * 64, "owner": None, "cost": plan["cost"]})
        self.assert_unreserved(plan, "pending doctor replacement")
        self.registry.path.write_bytes(ready)
        with self.registry._changing() as data:
            self.registry.find(data, VM)["source"] = "qk-base-ready"
        for action in ("stage", "bootstrap"):
            self.assert_unreserved(dict(plan, action=action), "became a ready baseline", "qk-base-ready")

    def test_setup_reservation_records_one_charge_and_binds_identities(self):
        plan = self.setup_plan(action="bootstrap")
        name = "qk-base-fixture"
        self.reserve(plan, name)
        setup = self.registry.read()["baselineSetups"][name]
        self.assertEqual(setup, {"profile": VM[1], "slots": [0, 1, 2, 3], "cost": plan["cost"], "model": True,
                                 "owner": {"pid": 1, "token": "f" * 32, "boot": "fixture-boot", "start": "1"},
                                 "storage": str(self.baselines.storage), "network": plan["network"],
                                 "image": None, "recipeId": plan["recipeId"], "identity": None,
                                 "bootstrapDirectory": None})
        self.assertTrue((self.here / host.BASELINE_SETUP_MARKER).exists())
        self.assert_refused_second(plan)
        found = self.vm(name).stat()
        self.baselines.created(name)
        self.assertEqual(self.registry.read()["baselineSetups"][name]["identity"], [found.st_dev, found.st_ino])
        self.assertEqual(host.environment_reservations(4), (set(range(4)), True))

    def assert_refused_second(self, plan):
        before = self.registry.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "needs recovery"): self.reserve(plan)
        self.assertEqual(self.registry.path.read_bytes(), before)

    def test_interrupted_reservation_write_keeps_the_journal_and_fails_closed(self):
        plan = self.setup_plan()
        before = self.registry.path.read_bytes()
        with patch.object(host.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError): self.reserve(plan)
        self.assertEqual(self.registry.path.read_bytes(), before)
        self.assertTrue((self.here / host.BASELINE_SETUP_MARKER).exists())
        with self.assertRaisesRegex(ValueError, "setup journal is missing"): self.registry.read()
        self.assertEqual(host.environment_reservations(4), (set(range(4)), True))

    def test_settlement_after_a_changed_registration_releases_the_charge_without_publishing(self):
        plan = self.setup_plan()
        self.reserve(plan)
        self.registry.change("pause", *VM)
        paused = self.registration()
        with self.assertRaisesRegex(ValueError, "changed during baseline setup"):
            self.baselines.clear("qk-probe-fixture", plan, {"osBuild": "24E248"})
        self.assertEqual(self.registration(), paused)
        self.assertEqual(self.registry.read()["baselineSetups"], {})
        with self.assertRaisesRegex(ValueError, "journal changed"):
            self.baselines.clear("qk-probe-fixture")
        self.reserve(self.setup_plan())
        self.baselines.clear("qk-probe-fixture", plan, pending=True)
        self.assertEqual(self.registration(), paused)
        self.assertEqual(self.registry.read()["baselineSetups"], {})

    def test_uncertain_recovery_settlement_retains_the_charge(self):
        plan = self.setup_plan()
        name = "qk-base-fixture"
        self.reserve(plan, name)
        journal = self.registry.read()["baselineSetups"][name]
        recovery = {"journalId": tart.plan_id(journal), "boot": "new-boot", "disposition": "quarantine-candidate",
                    "profile": VM[1], "preserved": {}}
        with self.assertRaisesRegex(ValueError, "journal changed before settlement"):
            self.baselines.clear(name, recovery=dict(recovery, journalId="0" * 64))
        with self.registry._changing() as data:
            self.registry.find(data, VM).update(source=name, baselineId="id", verifiedAt="2026-01-01T00:00:00Z")
        with self.assertRaisesRegex(ValueError, "before quarantine settlement"):
            self.baselines.clear(name, recovery=recovery)
        self.assertEqual(self.registry.read()["baselineSetups"], {name: journal})
        self.assertNotIn("baselineQuarantines", self.registry.read())
        self.assertEqual(host.environment_reservations(4), (set(range(4)), True))

    def test_binding_without_a_setup_is_refused_without_writing(self):
        before = self.registry.path.read_bytes()
        for bind in (self.baselines.journal.bind_resource, self.baselines.journal.bind_staging):
            with self.assertRaisesRegex(ValueError, "journal changed"): bind("qk-probe-fixture", [1, 2])
        self.assertEqual(self.registry.path.read_bytes(), before)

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
        with patch.object(farm, "environment_parent", return_value=mac), \
                patch.object(remote, "toolkit_qk", return_value=0) as send, \
                patch.object(farm_vm.subprocess, "run", side_effect=AssertionError("local process")):
            self.assertEqual(farm.main(["vm", "setup", VM[1], "--host", "worker",
                                        "--prepare-template", "base", "--plan"]), 0)
        self.assertIn("--prepare-template", send.call_args.args[1])
        self.assertIn("OTHER", send.call_args.args[1])
        with patch.object(farm, "environment_parent", return_value=mac), \
                patch.object(remote, "toolkit_qk", return_value=0) as send, \
                patch.object(farm_vm.subprocess, "run", side_effect=AssertionError("local process")):
            self.assertEqual(farm.main(["vm", "setup", VM[1], "--host", "worker",
                                        "--prepare-runner", "candidate", "--plan"]), 0)
        self.assertIn("--prepare-runner", send.call_args.args[1])
        self.assertIn("OTHER", send.call_args.args[1])

    def test_remote_attended_bootstrap_plans_here_and_applies_on_the_remote_desktop(self):
        mac = {"name": "worker", "id": "OTHER", "ssh": "fixture.invalid"}
        with patch.object(farm, "environment_parent", return_value=mac), \
                patch.object(remote, "toolkit_qk", return_value=0) as send, \
                patch.object(farm_vm.subprocess, "run", side_effect=AssertionError("local process")):
            self.assertEqual(farm.main(["vm", "setup", VM[1], "--host", "worker",
                                        "--prepare-bootstrap", "candidate", "--plan"]), 0)
            self.assertIn("OTHER", send.call_args.args[1])
            self.assertIn("--prepare-bootstrap", send.call_args.args[1])
            send.reset_mock()
            self.assertEqual(farm.main(["vm", "setup", VM[1], "--host", "worker",
                                       "--prepare-bootstrap", "candidate", "--apply", "a" * 64]), 0)
            self.assertEqual(send.call_args.args[1][-3:], ["--apply", "a" * 64, "--on-desktop"])

    def test_the_owner_accepts_one_xcode_archive_for_every_later_vm(self):
        candidate, plan = self.provisioned_candidate(licensed=False)
        # The guest would hold the whole Mac while its installer asked, so nothing starts before the owner accepts.
        self.assertEqual(plan["action"], "pending")
        self.assertIn(f"qk farm vm license {VM[1]} --host", plan["reason"])
        with patch.object(self.baselines, "native_first_boot") as launch:
            self.assertEqual(self.apply(template=candidate, bootstrap=True)["action"], "pending")
        launch.assert_not_called()
        facts = tart_bootstrap.xcode_license(self.here, VM[1], "27C47")
        self.assertFalse(facts["accepted"])
        with self.assertRaisesRegex(ValueError, "changed"):
            tart_bootstrap.xcode_license(self.here, VM[1], "27C47", "a" * 64)
        self.assertTrue(tart_bootstrap.xcode_license(self.here, VM[1], "27C47", facts["xcodeSha256"])["accepted"])
        accepted = self.plan(template=candidate, bootstrap=True)
        self.assertIn("accepted by the owner", accepted["xcodeLicense"])
        self.assertEqual(accepted["action"], "bootstrap")
        record = self.recipe_dir / tart_bootstrap.LICENSES
        self.assertEqual(record.stat().st_mode & 0o777, 0o600)
        # Another Xcode archive is not covered.
        record.write_text(json.dumps({"b" * 64: {}}))
        self.assertFalse(tart_bootstrap.xcode_license(self.here, VM[1], "27C47")["accepted"])
        record.chmod(0o644)
        self.assertEqual(self.plan(template=candidate, bootstrap=True)["action"], "pending")

    def test_only_a_typed_agree_at_a_terminal_accepts_the_license(self):
        mac = {"name": "worker", "id": "OTHER", "ssh": "fixture.invalid"}
        sent = []
        def answer(_, words, **options):
            sent.append(words)
            print("login words\n" + json.dumps({"xcodeBuild": "27C47", "xcodeSha256": "a" * 64, "accepted": "--record" in words}))
            return 0
        words = ["vm", "license", VM[1], "--host", "worker"]
        for terminal, typed, expected, records in ((False, "agree", 2, 0), (True, "", 1, 0), (True, "yes", 1, 0), (True, "agree", 0, 1)):
            sent.clear()
            with self.subTest(terminal=terminal, typed=typed), \
                    patch.object(farm, "environment_parent", return_value=mac), \
                    patch.object(remote, "toolkit_qk", side_effect=answer), \
                    patch.object(farm_vm.sys, "stdin", SimpleNamespace(isatty=lambda: terminal)), \
                    patch("builtins.input", return_value=typed):
                self.assertEqual(farm.main(words), expected)
            self.assertEqual(sum("--record" in words for words in sent), records)
            self.assertTrue(all("OTHER" in words for words in sent))

    def test_an_attended_step_runs_in_the_receivers_own_terminal(self):
        mac = {"name": "here", "id": self.registry.parent, "ssh": None}
        words = ["vm", "setup", VM[1], "--host", "here", "--parent-id", mac["id"], "--apply", "a" * 64, "--on-desktop"]
        here = {"state": "unlocked", "uid": os.getuid()}
        opened = []
        def launch(argv, **options):
            opened.append(argv)
            script = Path(argv[-1])
            self.assertEqual(argv[:4], ["/usr/bin/open", "-g", "-a", "Terminal"])
            text = script.read_text()
            self.assertIn("--host here", text)
            self.assertNotIn("--on-desktop", text)
            self.assertIn("a" * 64, text)
            (script.parent / "output.log").write_text("synthetic result\n")
            (script.parent / "status").write_text("2\n")
            self.addCleanup(baseline.shutil.rmtree, script.parent)
        with patch.object(farm, "environment_parent", return_value=mac), patch.object(farm_vm.subprocess, "run", side_effect=launch):
            for step in ("--prepare-bootstrap", "--prepare-runner"):
                with patch.object(farm_restart, "console", return_value=here):
                    self.assertEqual(farm.main([*words, step, "candidate"]), 2)
            self.assertEqual(len(opened), 2)
            for console in ({"state": "locked", "uid": os.getuid()}, {"state": "unlocked", "uid": os.getuid() + 1}):
                with self.subTest(console=console), patch.object(farm_restart, "console", return_value=console):
                    self.assertEqual(farm.main([*words, "--prepare-bootstrap", "candidate"]), 2)
            self.assertEqual(len(opened), 2)
        # A stage that needs no desktop still runs with nobody at the console.
        with patch.object(farm, "environment_parent", return_value=mac), \
                patch.object(farm_restart, "console", return_value={"state": "locked", "uid": os.getuid()}), \
                patch.object(farm_vm.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as direct:
            self.assertEqual(farm.main([*words, "--prepare-runner", "candidate"]), 0)
        self.assertTrue(json.loads(direct.call_args.args[0][-1])["stage"])

    def test_retired_private_observer_requires_a_new_recipe(self):
        self.recipe["runnerVersion"] = tart_runner.RETIRED_RUNNER_VERSIONS[0]
        self.approve()
        plan = self.plan()
        self.assertEqual(plan["action"], "pending")
        self.assertIn("retired", plan["reason"])
        self.probes.assert_not_called()

    def test_bootstrap_refuses_original_and_a_ready_generation(self):
        self.recipe.update(runnerVersion=tart_runner.RUNNER_VERSION, runnerPath=tart_runner.GUEST_PATH)
        self.approve()
        self.assertIn("QK-owned", self.plan(bootstrap=True)["reason"])
        candidate, _ = self.bootstrap_fixture()
        # A synthetic pass proves the guards still protect ready candidates.
        self.apply(template=candidate)
        self.assertIn("ready baseline", self.plan(template=candidate, bootstrap=True)["reason"])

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
            if words[2] == "/usr/bin/id": return "501" if words[3] == "-u" else "staff"
            if words[2] == "/usr/bin/env": return "absent" if "pwd.getpwnam" in words[-1] else "True"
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
            if words[2] == '/usr/bin/env': return 'absent' if 'pwd.getpwnam' in words[-1] else 'True'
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

    def test_fresh_desktop_requires_separate_qualified_session(self):
        self.recipe.update(profile("books"), contract=dict(CONTRACT, gui=True, mode=host.FRESH_MODE),
                           runnerVersion="qk-cli-4", runnerPath=tart_runner.GUEST_PATH,
                           ipsw={"path": "/approved.ipsw", "sha256": "a" * 64})
        self.approve()
        recipe_path = self.here / "tart-baselines" / (VM[1] + ".json")
        recipe_path.chmod(0o600)
        recipe = baseline.recipe_at(self.here, VM[1])
        plan = dict(self.plan(), mode=host.FRESH_MODE, network="none", installation=self.installation)
        observed = {"runnerVersion": "qk-cli-4", "diagnosticProtocol": 1,
                    "testIdentity": "confirmed", "visibleFileKeysEmpty": "unknown",
                    "primaryConsole": "test-user-present", "localMounts": "confirmed",
                    "noRoutableAddresses": "confirmed", "transportParent": "confirmed",
                    "guestWidePersonalAccounts": "unknown", "guestWideSigningKeys": "unknown",
                    "guestWidePrivacyGrants": "unknown", "allConsoleSessions": "unknown"}

        def guest(installation, *words, **kwargs):
            if words[2] == "/usr/bin/id": return "501" if words[3] == "-u" else "staff"
            if words[2] == "/usr/bin/env": return "absent" if "pwd.getpwnam" in words[-1] else "True"
            if words[2] == "/usr/bin/sw_vers": return "24E248" if words[3] == "-buildVersion" else "15.4"
            if words[2] == "/usr/bin/shasum": return recipe["runnerSha256"] + "  runner"
            if words[2] == "/usr/bin/otool": return "runner:\n /usr/lib/libSystem.B.dylib (compatibility version 1.0.0)"
            if words[2] == "/usr/bin/codesign": return ""
            if words[2].endswith("/xcodebuild"): return "Xcode 16.3\nBuild version 16E140"
            if words[2] == recipe["runnerPath"]:
                self.assertEqual(words[3:], ("baseline-probe", host.FRESH_MODE, "desktop"))
                return json.dumps(dict(observed, mode=host.FRESH_MODE))
            self.fail("unexpected guest operation")

        def endpoint(command, **options):
            self.assertEqual(command[:4], [self.installation["executable"], "exec", "-i", "qk-probe-fake"])
            self.assertEqual(command[4], recipe["runnerPath"])
            result = login.endpoint(["/qk-guest", command[5]], interactive=True, **options)
            reply = json.loads(result.stdout)
            if "runnerPath" in reply:
                reply["runnerPath"] = recipe["runnerPath"]
            return SimpleNamespace(returncode=result.returncode, stdout=json.dumps(reply).encode())

        @contextlib.contextmanager
        def running(plan, name):
            yield lambda *args: guest(self.installation, "exec", name, *args)

        with (patch.object(self.baselines, "running_guest", side_effect=running),
              patch.object(self.baselines, "check_bootstrap"),
              patch.object(baseline.wire, "call", side_effect=endpoint)):
            login = Login(fault="inspect", guarded=False)
            with self.assertRaisesRegex(ValueError, "guarded"):
                baseline.Baselines.probe(self.baselines, plan, recipe, "qk-probe-fake")
            self.assertIn("restore", login.calls)
            login = Login()
            measured = baseline.Baselines.probe(self.baselines, plan, recipe, "qk-probe-fake")
            self.assertEqual(login.calls[-3:], ["probe-launcher", "after-work", "restore"])
            self.assertEqual(measured["desktopProtocol"], "desktop-v1-books")
            self.assertEqual(measured["observations"]["guestWidePrivacyGrants"], "unknown")

    def test_approved_restore_image_resolution_checks_digest_and_build(self):
        path = self.home / "fixture.ipsw"
        path.write_bytes(b"synthetic restore image")
        self.recipe["ipsw"] = {"path": str(path), "sha256": tart.digest(path)}
        commands = []

        def run(words, **options):
            commands.append(words)
            self.assertTrue(options["check"])
            if words[0] == "/usr/bin/swiftc":
                self.assertEqual(Path(words[1]).read_text(), baseline.RESTORE_READER)
            elif "--entitlements" in words:
                self.assertEqual(plistlib.loads(Path(words[-2]).read_bytes()),
                                 {"com.apple.security.virtualization": True})
            return SimpleNamespace(stdout=json.dumps({"url": "file:///fixture.ipsw", "os": "15.4.0",
                                                       "build": "24E248"}))

        # The fixture patches restoration for all other cases. Restore only this function.
        with patch.object(baseline, "restore_image", REAL_RESTORE), \
                patch.object(baseline.subprocess, "run", side_effect=run):
            found = baseline.restore_image("approved", self.recipe)
            self.assertEqual(found["sha256"], self.recipe["ipsw"]["sha256"])
            compile_, sign, verify, reader = commands
            executable = compile_[-1]
            self.assertEqual(sign, ["/usr/bin/codesign", "--force", "--sign", "-", "--entitlements",
                                    str(Path(executable).parent / "entitlements.plist"), executable])
            self.assertEqual(verify, ["/usr/bin/codesign", "--verify", "--strict", executable])
            self.assertEqual(reader, [executable, str(path)])
            self.assertFalse(Path(executable).parent.exists())
            path.write_bytes(b"different image")
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                baseline.restore_image("approved", self.recipe)
            self.assertEqual(len(commands), 4)

    def test_restore_reader_refuses_to_run_without_verified_signature(self):
        with patch.object(baseline, "restore_image", REAL_RESTORE), \
                patch.object(baseline.subprocess, "run") as run:
            run.side_effect = [SimpleNamespace(), SimpleNamespace(),
                               baseline.subprocess.CalledProcessError(1, "codesign")]
            with self.assertRaisesRegex(ValueError, "compatible restore image could not be resolved"):
                baseline.restore_image("latest", self.recipe)
            self.assertEqual(run.call_count, 3)
            self.assertFalse(Path(run.call_args.args[0][-1]).parent.exists())
