"""An isolation requirement is data. Even an explicit destination cannot run an isolated job yet."""
import contextlib
from io import StringIO
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

import host_isolation
from queuekeeper import cli, config, isolation, plugins, postflight, remote

CLI = {"kind": "clean-vm", "profile": "cli-v1"}
VM = {"kind": "clean-vm", "profile": "books-ui-v1"}
COMMAND = {"command": ["scripts/check-install"]}


def project(**options):
    return {"schemaVersion": 1, "name": "example", "lanes": {"install": {**COMMAND, **options}}}


class Settings(unittest.TestCase):
    def test_isolated_lanes_preserve_the_sandbox_and_do_not_select_a_lane(self):
        data = project(isolation=CLI, sandbox=True, compileFirst=["build"])
        data["lanes"].update(reader={"command": ["scripts/check-reader"], "isolation": VM, "foreground": True},
                             unit={"command": ["test"]})
        data["queue"] = {"lanes": ["unit"]}
        parsed = config.parse(json.dumps(data))
        self.assertEqual(parsed, data)
        self.assertEqual(config.gate_lanes(parsed), ["unit"])
        isolation.check(parsed, ["unit"], {})
        with patch.object(plugins, "SANDBOX_REFUSALS", [lambda lane: "incompatible tool"]):
            with self.assertRaisesRegex(ValueError, "incompatible tool"): config.parse(json.dumps(data))

    def test_strict_object_and_profile_match_the_schema(self):
        schema = json.loads((config.TOOLKIT_ROOT / "src/python/queuekeeper/queuekeeper.schema.json").read_text())
        lane = schema["properties"]["lanes"]["additionalProperties"]
        field = lane["properties"]["isolation"]
        self.assertIn("isolation", lane["oneOf"][0]["propertyNames"]["enum"])
        self.assertNotIn("isolation", lane["oneOf"][1]["propertyNames"]["enum"])
        self.assertFalse(field["additionalProperties"])
        self.assertEqual(set(field["properties"]), set(field["required"]) | {"mode", "systemKeychain", "network"})
        self.assertEqual(set(field["required"]), {"kind", "profile"})
        self.assertEqual(field["properties"]["kind"]["enum"], list(isolation.KINDS))
        profile = field["properties"]["profile"]
        for name in ("", "-x", "a-", "a--b", ".", "..", "path/to", "user@host", "mac.local", "a:b",
                     "https://example.com", "a b", "a\n", "a;id", "$(id)", "~", "a" * 64):
            with self.subTest(name=name):
                self.assertFalse(re.search(profile["pattern"], name) and len(name) <= profile["maxLength"])
                with self.assertRaisesRegex(ValueError, "profile"):
                    config.parse(json.dumps(project(isolation={**CLI, "profile": name})))
        for bad in (None, True, {}, "clean-vm", {"kind": "clean-vm"}, {"profile": "cli"},
                    {**CLI, "url": "oops"}, {**CLI, "kind": "native"}, {**CLI, "kind": "clean-user"}, {**VM, "profile": 42}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "install.isolation"):
                config.parse(json.dumps(project(isolation=bad)))

    def test_project_vm_choices_have_neutral_defaults_and_protected_limits(self):
        default = project(isolation=VM)
        self.assertEqual(isolation.vm_policy(default), {"placement": "either", "maxConcurrent": None})
        local = dict(default, vmPolicy={"placement": "local", "maxConcurrent": 2})
        remote_policy = dict(default, vmPolicy={"placement": "remote", "maxConcurrent": 1})
        self.assertEqual(config.parse(json.dumps(local)), local)
        self.assertEqual(isolation.effective_vm_policy(default, remote_policy),
                         {"placement": "remote", "maxConcurrent": 1})
        with self.assertRaisesRegex(ValueError, "conflicting"):
            isolation.effective_vm_policy(local, remote_policy)
        for malformed in ({"placement": "somewhere"}, {"maxConcurrent": 0}, {"maxConcurrent": True}):
            with self.assertRaisesRegex(ValueError, "vmPolicy"):
                config.parse(json.dumps(dict(default, vmPolicy=malformed)))
        self.assertNotEqual(isolation.addition("clean-vm:books-ui-v1:fresh-provisioning"),
                            isolation.addition("clean-vm:books-ui-v1"))

    def test_system_keychain_policy_round_trips_and_requires_agreement(self):
        selected = {**VM, "mode": "fresh-provisioning", "systemKeychain": "allow-system-records"}
        request = isolation.requirement("lane", selected)
        self.assertEqual(request._asdict(), selected)
        self.assertEqual(isolation.addition(str(request)), request)
        self.assertTrue(request.matches({"mode": "fresh-provisioning", "systemKeychain": "allow-system-records"}))
        self.assertFalse(request.matches({"mode": "fresh-provisioning"}))
        ordinary = isolation.requirement("lane", {**VM, "mode": "fresh-provisioning"})
        self.assertFalse(ordinary.matches(selected))
        with self.assertRaisesRegex(ValueError, "conflicting"):
            isolation.resolve("lane", ordinary, request)
        for value in ({**selected, "mode": "strict"}, {**selected, "systemKeychain": None}, {**selected, "systemKeychain": "anything"}):
            with self.assertRaises(ValueError):
                isolation.requirement("lane", value)
        with self.assertRaises(ValueError):
            config.parse(json.dumps(project(isolation=selected, foreground=True)))

    def test_named_hosts_round_trip_and_nothing_wider_is_taken(self):
        request = isolation.requirement("lane", {**VM, "network": ["b.example.com:443", "*.A.example:443"]})
        self.assertEqual(request.network, ("*.a.example:443", "b.example.com:443"))
        self.assertEqual(isolation.requirement("lane", request._asdict()), request)
        self.assertEqual(isolation.addition(str(request)), request)
        with self.assertRaisesRegex(ValueError, "conflicting"):
            isolation.resolve("lane", isolation.requirement("lane", VM), request)
        schema = json.loads((config.TOOLKIT_ROOT / "src/python/queuekeeper/queuekeeper.schema.json").read_text())
        pattern = schema["properties"]["lanes"]["additionalProperties"]["properties"]["isolation"]["properties"]["network"]["items"]["pattern"]
        for entry in ("b.example.com:443", "*.a.example:443"): self.assertRegex(entry, pattern)
        for value in ([], "example.com:443", ["example.com"], ["*:443"], ["*"], ["localhost"], ["localhost:80"],
                      ["192.168.1.1:443"], ["example.com:70000"], ["/var/run/x.sock"], [443]):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "by name"):
                isolation.requirement("lane", {**VM, "network": value})
        with self.assertRaisesRegex(ValueError, "network for GUI work"):
            config.parse(json.dumps(project(isolation=request._asdict(), foreground=True, unlockedScreen=True)))

    def test_a_freshly_provisioned_vm_can_serve_gui_work(self):
        desktop = {"foreground": True, "unlockedScreen": True}
        fresh = {**VM, "mode": "fresh-provisioning"}
        parsed = config.parse(json.dumps(project(isolation=fresh, **desktop)))
        self.assertEqual(parsed["lanes"]["install"]["isolation"], fresh)
        with self.assertRaisesRegex(ValueError, "systemKeychain for GUI work"):
            config.parse(json.dumps(project(isolation={**fresh, "systemKeychain": "allow-system-records"}, **desktop)))

    def test_only_admitted_top_level_commands(self):
        for invalid in ({"resource": "self"}, {"devices": ["phone"]}, {"deviceRunMinutes": 1},
                        {"command": ["python3", "scripts/qk", "devices", "pass", "--device", "phone"]},
                        {"compileFirst": ["qk", "devices", "pass"]}):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "queue.lanes"):
                config.parse(json.dumps(project(isolation=CLI, **invalid)))
        for member in (False, True):
            data = project()
            data["lanes"]["pair"] = {"parallel": ["install"]}
            data["lanes"]["install" if member else "pair"]["isolation"] = VM
            with self.subTest(member=member), self.assertRaisesRegex(ValueError, "queue.lanes"):
                config.parse(json.dumps(data))

    def test_shortcuts_include_the_implicit_docs_check(self):
        data = project(isolation=VM, resource="light", timeout=30)
        self.assertIn("isolation", config.quick_check(data["lanes"]["install"]))
        for route in ("quick", "preflight"):
            with self.subTest(route=route), self.assertRaisesRegex(ValueError, "queue.lanes"):
                config.parse(json.dumps({**data, "queue": {route: ["install"]}}))
        for lane in (data["lanes"]["install"], {"command": ["qk", "docs", "check"], "isolation": VM},
                     {"command": config.IMPLICIT_DOCS, "isolation": VM}):
            with self.subTest(lane=lane), self.assertRaisesRegex(ValueError, "quick check"):
                config.parse(json.dumps({**data, "lanes": {"docs": lane}}))


class Runs(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.policy = base / "project", base / "operator"
        self.root.mkdir()
        self.policy.mkdir()
        self.enterContext(patch.object(isolation.offload_host, "admission_directory", return_value=self.policy))

    def require(self, **lanes):
        (self.policy / isolation.FILE).write_text(json.dumps({str(self.root): lanes}))

    def refused(self, data, status, *words):
        data["plugins"] = [{"module": "must_not_import", "path": "hooks"}]
        data["lanes"]["provision"] = {"command": ["setup"]}
        (self.root / config.FILE).write_text(json.dumps(data))
        out = StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stderr(out))
            spies = [stack.enter_context(patch.object(module, name)) for module, name in (
                (cli, "pin_run"), (cli, "load_plugins"), (plugins, "load"), (plugins, "command_environment"),
                (plugins, "recover"), (remote, "main"), (cli, "provisioned_here"), (cli, "compile_first"),
                (cli, "admitted_here"), (cli.processes, "run"))]
            self.assertEqual(cli.main(["--project", str(self.root), *words]), status, out.getvalue())
            for spy in spies: spy.assert_not_called()
        self.assertFalse((self.root / ".build").exists())
        return out.getvalue()

    def test_local_remote_and_added_requirements_stop_before_plugins(self):
        for words in (["run", "--here"], ["run", "--offload-only"], ["remote", "run", "--host", "fixture"]):
            with self.subTest(words=words):
                self.assertIn("clean-vm:cli-v1", self.refused(project(isolation=CLI, compileFirst=["build"]),
                                                            78, *words, "install"))
                self.assertIn("clean-vm:books-ui-v1", self.refused(project(), 78, *words, "--isolation",
                                                                  "clean-vm:books-ui-v1", "install"))
        self.refused(project(isolation=VM), 2, "remote", "run", "--device", "phone", "install")
        self.refused(project(isolation={**VM, "mode": "fresh-provisioning", "systemKeychain": "allow-system-records"}),
                     2, "run", "--unlocked-screen", "install")
        self.refused(project(), 2, "run", "--isolation", "clean-vm:p", "docs")

    def test_operator_and_one_run_can_only_strengthen(self):
        self.require(install=CLI)
        self.refused(project(), 78, "run", "install")
        self.refused(project(isolation=CLI), 78, "run", "install", "--isolation=clean-vm:cli-v1")
        self.refused(project(isolation=VM), 2, "run", "install")
        self.refused(project(resource="self"), 2, "run", "install")
        for word in ("native", "clean-user:cli-v1", "clean-vm:other", "clean-vm:../home", "clean-vm:"):
            with self.subTest(word=word):
                self.refused(project(), 2, "run", "--isolation", word, "--isolation", "clean-vm:cli-v1", "install")
        data = project()
        data["lanes"]["pair"] = {"parallel": ["install"]}
        self.refused(data, 2, "run", "pair")
        self.refused({**project(), "queue": {"preflight": ["install"]}}, 2, "preflight")

    def test_pre_push_and_postflight_stop_before_the_project_launcher(self):
        data = project(isolation=VM)
        data["queue"] = {"lanes": ["install"]}
        with patch.object(cli.pre_push, "pushed", return_value=(["HEAD"], ["code"])), \
                patch.object(sys, "stdin", StringIO()):
            self.refused(data, 78, "pre-push")
        log = self.root / "postflight.log"
        with patch.object(postflight, "launcher") as launcher:
            self.assertEqual(postflight.run_lane(self.root, "install", log), 78)
            launcher.assert_not_called()
        self.assertIn("clean-vm:books-ui-v1", log.read_text())

    def test_invalid_or_unreadable_operator_settings_never_fall_back_to_native(self):
        self.require(install={"kind": "clean-vm"})
        self.refused(project(), 2, "run", "install")
        (self.policy / isolation.FILE).write_text("{")
        self.refused(project(), 2, "run", "install")

    def test_an_optional_lane_leaves_the_native_command_and_its_arguments_alone(self):
        data = project(isolation=VM)
        data["lanes"]["unit"] = {"command": [sys.executable, "-c",
            "import sys, pathlib; pathlib.Path('seen').write_text(' '.join(sys.argv[1:]))"]}
        (self.root / config.FILE).write_text(json.dumps(data))
        self.require(install=VM)
        with patch.object(cli, "refresh_policy", return_value="policy"), patch.object(cli, "source_identity", return_value={}), \
                host_isolation.unrecorded(), contextlib.redirect_stdout(StringIO()):
            status = cli.main(["--project", str(self.root), "run", "--here", "unit", "--", "--isolation", "own"])
        self.assertEqual(status, 0)
        self.assertEqual((self.root / "seen").read_text(), "--isolation own")
