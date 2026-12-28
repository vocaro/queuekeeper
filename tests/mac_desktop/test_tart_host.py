"""Tart setup uses fake Macs, a synthetic signed-bundle layout, and fake platform checks."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import host_isolation
from queuekeeper import farm, offload_host, providers, remote
from queuekeeper_mac_desktop import farm_vm, tart_host as tart


FACTS = {"macOS": "15.4", "appleSilicon": True, "virtualization": True}
REQUEST = {"version": 1, "parentId": "FAKE-MAC", "profile": "books-ui-v1", "network": "none",
           "install": False, "planId": None}


def archive(path, entries=None):
    if entries is None:
        entries = [("tart.app/Contents/MacOS/tart", b"fake executable", 0o755),
                   ("tart.app/Contents/Info.plist", plistlib.dumps({"CFBundleIdentifier": tart.RELEASE["identifier"],
                                                                  "CFBundleExecutable": "tart"}), 0o644),
                   ("tart.app/Contents/embedded.provisionprofile", b"fake profile", 0o644),
                   ("tart.app/Contents/Resources/asset", b"fake asset", 0o644)]
    with tarfile.open(path, "w:gz") as output:
        for name, data, mode in entries:
            member = tarfile.TarInfo(name)
            member.mode = mode
            member.size = len(data)
            output.addfile(member, io.BytesIO(data))


class PreparedRecords(unittest.TestCase):
    def test_a_vm_prepared_earlier_still_names_this_tart(self):
        """The id in a prepared VM's record covers all that the probe returns; a changed one refuses every such VM."""
        path = host_isolation.executable(Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "tart",
                                         "#!/bin/sh\nexit 0\n")
        run = ("--no-graphics", "--no-audio", "--no-usb-accessories", "--no-clipboard", "--net-bridged <name>",
               "--net-softnet", "--net-softnet-allow <list>", "--net-fd <fd>", "--provisioning-opts <opts>",
               "--vsock-socket <path>", "--dir <share>")
        answers = {"--version": "2.43.0",
                   "--help": "".join(f"  {name}  text\n" for name in (*tart.REQUIRED_COMMANDS, "exec")),
                   "run": "".join(f"  {flag}  text\n" for flag in run)}
        with patch.object(tart, "command", side_effect=lambda words: answers[words[1]]):
            found = tart.probe(path, "manual")
        self.assertEqual(found, {
            "origin": "manual", "executable": str(path), "sha256": tart.digest(path), "version": "2.43.0",
            "commands": ["clone", "create", "delete", "get", "ip", "list", "run", "stop"],
            "runOptions": ["--no-graphics", "--net-fd", "--net-softnet", "--provisioning-opts", "--vsock-socket", "--dir"],
            "baselineCommands": ["exec"],
            "baselineRunOptions": ["--no-graphics", "--no-audio", "--no-usb-accessories", "--no-clipboard"]})


class Fixture(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.base / "home"
        self.home.mkdir()
        self.directory = self.base / "state"
        self.directory.mkdir()
        self.tart = tart.Tart(self.directory, self.home)
        self.archive = self.base / "tart.tar.gz"
        archive(self.archive)
        self.release = {**tart.RELEASE, "sha256": tart.digest(self.archive)}
        self.enterContext(patch.object(tart, "RELEASE", self.release))
        self.enterContext(patch.object(tart, "host_platform", return_value=FACTS))
        self.enterContext(patch.object(tart, "hardware_id", return_value="FAKE-MAC"))
        self.enterContext(patch.object(tart.Tart, "standard_locations", return_value=[]))
        self.enterContext(patch.object(tart.shutil, "which", return_value=None))
        self.commands = self.enterContext(patch.object(tart, "command", side_effect=self.command))
        self.fetch = self.enterContext(patch.object(tart, "download", side_effect=self.download))

    def command(self, words):
        if str(words[0]).startswith("/usr/"): return ""
        if words[1:] == ["--version"]: return self.release["version"]
        if words[1:] == ["--help"]:
            return "SUBCOMMANDS:\n" + "\n".join(f"  {name}  description" for name in tart.REQUIRED_COMMANDS)
        if words[1:] == ["run", "--help"]:
            return "  --no-graphics  option\n  --net-fd <fd>  option"
        self.fail(f"unexpected platform command: {words}")

    def download(self, release, path):
        self.assertEqual(release, self.release)
        shutil.copyfile(self.archive, path)

    def settings(self, **value):
        (self.directory / "tart-settings.json").write_text(json.dumps(value))

    def external(self):
        return host_isolation.executable(self.home / "tart", "#!/bin/sh\nexit 0\n")

    def plan(self, **options):
        request = dict(REQUEST, **options)
        found = self.tart.plan(request)
        return found, dict(request, planId=tart.plan_id(found))

    def install(self):
        plan, request = self.plan(install=True)
        self.assertEqual(plan["action"], "install")
        return self.tart.apply(request)


class Discovery(Fixture):
    def test_existing_configured_and_standard_installations_need_no_package_manager(self):
        executable = self.external()
        for origin in ("configured", "manual", "homebrew"):
            with self.subTest(origin=origin):
                self.settings(**({"executable": str(executable)} if origin == "configured" else {}))
                with patch.object(self.tart, "standard_locations", return_value=[(origin, executable)]):
                    plan, request = self.plan(install=True)
                    self.assertEqual(plan["installation"]["origin"], origin)
                    self.assertEqual(plan["installation"]["sha256"], tart.digest(executable))
                    self.assertEqual(plan["installation"]["executable"], str(executable.resolve()))
                    self.assertEqual(plan["installation"]["version"], self.release["version"])
                    self.assertNotIn("networkHelper", plan)
                    self.assertEqual(self.tart.apply(request), plan)
        self.assertEqual(executable.read_text(), "#!/bin/sh\nexit 0\n")
        self.fetch.assert_not_called()
        self.assertFalse(self.tart.root.exists())

    def test_missing_incompatible_disabled_manual_and_plan_only_do_not_download(self):
        plan, request = self.plan()
        self.assertEqual(plan["action"], "manual")
        self.assertEqual(self.tart.apply(request), plan)
        self.settings(allowInstall=False)
        plan, request = self.plan(install=True)
        self.assertEqual(plan["action"], "manual")
        self.assertEqual(self.tart.apply(request), plan)
        self.settings(executable=str(self.home / "missing"))
        plan, request = self.plan(install=True)
        self.assertEqual(plan["action"], "manual")
        self.assertTrue(plan["problems"])
        self.assertEqual(self.tart.apply(request), plan)
        self.settings(enabled=False)
        plan, request = self.plan(install=True)
        self.assertEqual(plan["action"], "disabled")
        self.assertEqual(self.tart.apply(request), plan)
        self.commands.assert_not_called()
        self.settings()
        plan, _ = self.plan(install=True)
        self.assertEqual(plan["release"], self.release)
        self.fetch.assert_not_called()
        self.assertFalse(self.tart.root.exists())

    def test_external_copy_does_not_depend_on_qk_activation_record(self):
        executable = self.external()
        self.tart.root.mkdir()
        self.tart.active.write_text("broken activation")
        self.settings(executable=str(executable))
        plan, request = self.plan(install=True)
        self.assertEqual(plan["action"], "use-existing")
        self.assertEqual(self.tart.apply(request), plan)
        self.fetch.assert_not_called()
        self.assertEqual(self.tart.active.read_text(), "broken activation")

    def test_old_or_incomplete_external_cli_has_no_claimed_capabilities(self):
        executable = self.external()
        self.settings(executable=str(executable))
        for text in ("1.2.3", "2.0.0"):
            with patch.object(tart, "command", return_value=text):
                plan, _ = self.plan(install=True)
                self.assertEqual(plan["action"], "manual")
                self.assertIsNone(plan["installation"])
        self.fetch.assert_not_called()

    def test_ineligible_platform_never_downloads(self):
        for facts in (dict(FACTS, appleSilicon=False), dict(FACTS, virtualization=False), dict(FACTS, macOS="12.6")):
            with patch.object(tart, "host_platform", return_value=facts):
                plan, request = self.plan(install=True)
                self.assertEqual(plan["action"], "unavailable")
                self.assertEqual(self.tart.apply(request), plan)
        self.fetch.assert_not_called()


class Installer(Fixture):
    def test_full_bundle_activated_and_healthy_retry_is_a_noop(self):
        found = self.install()
        self.assertEqual(found["action"], "use-existing")
        self.assertEqual(found["installation"]["origin"], "managed")
        generation = self.tart.root / "versions" / self.tart.generation()
        self.assertEqual(Path(found["installation"]["executable"]), generation.resolve() / tart.EXECUTABLE)
        self.assertEqual((generation / "tart.app/Contents/embedded.provisionprofile").read_bytes(), b"fake profile")
        self.assertEqual((generation / "tart.app/Contents/Resources/asset").read_bytes(), b"fake asset")
        plan, request = self.plan(install=True)
        self.assertEqual(self.tart.apply(request), plan)
        self.fetch.assert_called_once()
        requirements = [words[-2] for words, in (entry.args for entry in self.commands.call_args_list)
                        if words[0] == "/usr/bin/codesign"]
        self.assertTrue(requirements)
        for requirement in requirements:
            self.assertTrue(requirement.startswith("-R=anchor apple generic and identifier"))
            self.assertIn(f'identifier "{self.release["identifier"]}"', requirement)
            self.assertIn(f'certificate leaf[subject.OU] = "{self.release["team"]}"', requirement)
            self.assertIn("certificate leaf[field.1.2.840.113635.100.6.1.13] exists", requirement)
        self.assertTrue(any(entry.args[0][0] == "/usr/sbin/spctl" for entry in self.commands.call_args_list))

    def test_download_digest_signature_metadata_and_interruption_leave_no_activation(self):
        cases = ("digest", "codesign", "spctl", "metadata", "interrupted")
        for case in cases:
            with self.subTest(case=case):
                archive(self.archive)
                self.release["sha256"] = tart.digest(self.archive)
                self.fetch.side_effect = self.download
                self.commands.side_effect = self.command
                if case == "digest": self.release["sha256"] = "0" * 64
                if case in ("codesign", "spctl"):
                    def reject(words):
                        if Path(words[0]).name == case: raise ValueError("bad signature or assessment")
                        return self.command(words)
                    self.commands.side_effect = reject
                if case == "metadata":
                    archive(self.archive, [("tart.app/Contents/MacOS/tart", b"fake", 0o755)])
                    self.release["sha256"] = tart.digest(self.archive)
                if case == "interrupted":
                    def interrupted(release, target):
                        target.write_bytes(b"partial")
                        raise OSError("interrupted")
                    self.fetch.side_effect = interrupted
                with self.assertRaises((ValueError, OSError)):
                    self.install()
                self.assertIsNone(self.tart.generation())
                self.assertEqual(list((self.tart.root / "versions").iterdir()), [])
                self.assertEqual(list(self.tart.root.glob("stage-*")), [])

    def test_unsafe_archive_members_are_refused(self):
        for name in ("../escaped", "/absolute", "tart.app/../escape"):
            with self.subTest(name=name):
                archive(self.archive, [(name, b"bad", 0o644)])
                self.release["sha256"] = tart.digest(self.archive)
                with self.assertRaisesRegex(ValueError, "unsafe member"):
                    self.install()
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE):
            with tarfile.open(self.archive, "w:gz") as output:
                entry = tarfile.TarInfo("link")
                entry.type, entry.linkname = kind, "../../outside"
                output.addfile(entry)
            self.release["sha256"] = tart.digest(self.archive)
            with self.assertRaisesRegex(ValueError, "unsafe member"):
                self.install()
        self.assertFalse((self.base / "escaped").exists())

    def test_reviewed_plan_cannot_change_before_or_during_install(self):
        _, request = self.plan(install=True)
        self.settings(allowInstall=False)
        with self.assertRaisesRegex(ValueError, "plan changed"):
            self.tart.apply(request)
        self.fetch.assert_not_called()
        self.settings()
        _, request = self.plan(install=True)
        def changed(release, target):
            self.download(release, target)
            self.settings(enabled=False)
        self.fetch.side_effect = changed
        with self.assertRaisesRegex(ValueError, "plan changed"):
            self.tart.apply(request)
        self.assertIsNone(self.tart.generation())

    def test_simultaneous_setup_only_downloads_once(self):
        _, request = self.plan(install=True)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.tart.apply, request) for _ in range(2)]
        outcomes = []
        for future in futures:
            try: outcomes.append(future.result()["action"])
            except ValueError as error: outcomes.append(str(error))
        self.assertEqual(outcomes.count("use-existing"), 1)
        self.assertEqual(sum("plan changed" in outcome for outcome in outcomes), 1)
        self.fetch.assert_called_once()

    def test_failed_validation_or_activation_keeps_prior_generation(self):
        self.install()
        previous = self.tart.generation()
        old = self.tart.root / "versions" / previous
        old_facts = (old / tart.EXECUTABLE).read_bytes()
        actual_probe = tart.probe
        def incompatible(executable, origin):
            if previous in str(executable): raise ValueError("old copy not compatible")
            if "versions" in str(executable): raise ValueError("final validation failed")
            return actual_probe(executable, origin)
        with patch.object(tart, "probe", side_effect=incompatible):
            with self.assertRaisesRegex(ValueError, "final validation failed"):
                self.install()
        self.assertEqual(self.tart.generation(), previous)
        self.assertEqual((old / tart.EXECUTABLE).read_bytes(), old_facts)
        self.assertEqual(list((self.tart.root / "versions").iterdir()), [old])
        self.assertEqual(self.plan()[0]["action"], "use-existing")

        def needs_replacement(executable, origin):
            if previous in str(executable): raise ValueError("old copy not compatible")
            return actual_probe(executable, origin)
        with patch.object(tart, "probe", side_effect=needs_replacement), \
                patch.object(tart.os, "replace", side_effect=OSError("activation interrupted")):
            with self.assertRaisesRegex(OSError, "activation interrupted"):
                self.install()
        self.assertEqual(self.tart.generation(), previous)
        self.assertEqual(list((self.tart.root / "versions").iterdir()), [old])


class Dispatch(Fixture):
    def test_local_tart_setup_starts_the_toolkits_program_without_an_inherited_import_path(self):
        seen = []
        def run(words, **options):
            seen.append((words, options))
            raise subprocess.SubprocessError
        args = type("Args", (), {"profile": "books", "parent_id": None, "recover_setup": False, "from_ipsw": None,
                                 "from_template": None, "prepare_template": None, "prepare_runner": None,
                                 "prepare_bootstrap": None, "install_tart": False, "network": None, "apply": None})()
        with patch.dict(os.environ, {"PYTHONPATH": "/project"}), \
                patch.object(offload_host, "environment_operator"), patch.object(farm_vm.subprocess, "run", side_effect=run), \
                self.assertRaisesRegex(ValueError, "did not confirm"):
            farm_vm.setup({"name": "here", "id": "PARENT", "ssh": None}, args)
        (words, options), = seen
        self.assertEqual(words[1], str(providers.tart_setup_program()))
        self.assertNotIn("PYTHONPATH", options["env"])

    def test_local_and_remote_setup_use_receiving_host_only(self):
        remote_directory = self.base / "remote"
        remote_directory.mkdir()
        sent = []
        def ask(ssh, request, **kwargs):
            self.assertEqual(ssh, "fixture.invalid")
            self.assertEqual(kwargs["program"].name, "tart_host.py")
            sent.append(request)
            with patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(remote_directory)}):
                return tart.answer(request)
        output = io.StringIO()
        parent = {"name": "worker", "id": "FAKE-MAC", "ssh": "fixture.invalid"}
        arguments = ["vm", "setup", "books-ui-v1", "--host", "worker", "--install-tart"]
        with patch.object(farm, "environment_parent", return_value=parent), patch.object(remote, "ask", side_effect=ask), \
                patch.object(farm_vm.subprocess, "run", side_effect=AssertionError("local process")), \
                patch("sys.stdout", output):
            self.assertEqual(farm.main([*arguments, "--plan"]), 0)
            plan = json.loads(output.getvalue())
            output.seek(0)
            output.truncate()
            self.assertEqual(farm.main([*arguments, "--apply", plan["planId"]]), 0)
        self.assertEqual(len(sent), 2)
        self.assertFalse(self.tart.root.exists())
        self.assertTrue((remote_directory / "tart/active.json").is_file())

    def test_local_setup_calls_the_same_provider_with_the_local_parent(self):
        parent = {"name": "here", "id": "FAKE-MAC", "ssh": None}
        received = []
        def local(words, **kwargs):
            self.assertEqual(Path(words[1]).name, "tart_host.py")
            received.append(json.loads(words[2]))
            with patch.dict(os.environ, {"HEAVY_SLOT_DIR": str(self.directory)}):
                return farm_vm.subprocess.CompletedProcess(words, 0, json.dumps(tart.answer(received[-1])))
        output = io.StringIO()
        with patch.object(farm, "environment_parent", return_value=parent), \
                patch.object(remote, "ask", side_effect=AssertionError("remote process")), \
                patch.object(farm_vm.subprocess, "run", side_effect=local), patch("sys.stdout", output):
            self.assertEqual(farm.main(["vm", "setup", "books-ui-v1", "--host", "here", "--plan"]), 0)
        self.assertEqual(json.loads(output.getvalue())["action"], "manual")
        self.assertEqual(received, [REQUEST])
        self.fetch.assert_not_called()

    def test_both_ends_refuse_project_commands_and_wrong_parent(self):
        with patch.dict(os.environ, {"QUEUEKEEPER_LANE": "unit"}):
            with self.assertRaisesRegex(ValueError, "only the operator"):
                tart.answer(REQUEST)
            with self.assertRaisesRegex(ValueError, "only the operator"):
                offload_host.environment_operator()
        with self.assertRaisesRegex(ValueError, "hardware UUID"):
            tart.answer(dict(REQUEST, parentId="WRONG"))
        with self.assertRaisesRegex(ValueError, "invalid Tart setup request"):
            tart.answer(dict(REQUEST, url="https://fixture.invalid/tart"))
        self.fetch.assert_not_called()
