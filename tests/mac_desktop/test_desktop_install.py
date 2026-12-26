"""Offline service packaging and attended installer logic in private directories."""
import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest import mock

import host_isolation
from queuekeeper_mac_desktop import desktop_install, desktop_service, tart_desktop_service, tart_runner, tart_bootstrap
from test_support.guest_desktop import profile


class Installation(unittest.TestCase):
    def test_approved_payload_install_and_fenced_removal(self):
        with tempfile.TemporaryDirectory(prefix="qk-desktop-install-") as folder:
            root = Path(folder).resolve()
            artifact = root / tart_runner.RUNNER_VERSION
            artifact.write_bytes(b"synthetic hardened native artifact")
            artifact.chmod(0o600)
            directory = root / "offline"
            directory.mkdir(mode=0o700)
            recipe = profile("ui")
            recipe.update(runnerVersion=tart_runner.RUNNER_VERSION, runnerPath=tart_runner.GUEST_PATH,
                          runnerSha256=hashlib.sha256(artifact.read_bytes()).hexdigest())
            public = tart_desktop_service.build(directory, recipe, artifact, "/approved/python3.14", "c" * 64, "d" * 64,
                                                key="b" * 64)
            self.assertNotIn("key", public)
            approval = json.loads((directory / tart_desktop_service.APPROVAL).read_bytes())
            self.assertEqual(approval["key"], "b" * 64)
            self.assertEqual((directory / tart_desktop_service.APPROVAL).stat().st_mode & 0o777, 0o600)
            recipe["desktopService"] = approval
            materials = {tart_desktop_service.PAYLOAD: {"sha256": approval["payloadSha256"]},
                         tart_desktop_service.INSTALLER: {"sha256": approval["installerSha256"]},
                         "tart-guest-agent": {"sha256": approval["agentSha256"]}}
            tart_desktop_service.verify_materials(recipe, materials)
            with self.assertRaises(ValueError):
                tart_desktop_service.verify_materials(recipe, {})
            contents, config = desktop_install.approved(directory / tart_desktop_service.PAYLOAD, approval["payloadSha256"])
            with self.assertRaises(ValueError):
                desktop_install.approved(directory / tart_desktop_service.PAYLOAD, "0" * 64)
            self.assertEqual(config["key"], approval["key"])
            self.assertEqual(contents["runner"], artifact.read_bytes())
            installed = root / "installed"
            state = root / "state"
            plist = root / "daemon.plist"
            active = False
            calls = []

            def launch(*args, check=True):
                nonlocal active
                calls.append(args)
                if args[0] == "bootstrap":
                    active = True
                elif args[0] == "bootout":
                    active = False
                return active

            options = dict(root=installed, state=state, plist=plist, owner=os.getuid(), launch=launch, boundary=root)
            # As the guest installer runs it. qk-test starts the runner, so it has to get through the folder.
            before = os.umask(0o077)
            try: desktop_install.install(contents, config, **options)
            finally: os.umask(before)
            self.assertTrue(active)
            self.assertEqual([path.stat().st_mode & 0o777 for path in (installed, installed / "runner", state)], [0o755, 0o755, 0o700])
            self.assertEqual((installed / "config.json").stat().st_mode & 0o777, 0o600)
            with self.assertRaises(ValueError):
                desktop_install.install(contents, config, **options)
            journal = desktop_service.Journal(state)
            desktop_service.LoginCheckpoint(journal, lambda: "a" * 64)
            journal.save({"phase": "working"})
            with self.assertRaises(ValueError):
                desktop_install.remove(contents, config, socket=root / "socket", **options)
            self.assertTrue(active)
            journal.save({"phase": "restored"})
            desktop_install.remove(contents, config, socket=root / "socket", **options)
            self.assertFalse(active)
            self.assertFalse(installed.exists())
            self.assertFalse(state.exists())

    def test_protected_picker_bundle_is_part_of_payload_and_removed_with_it(self):
        with tempfile.TemporaryDirectory(prefix="qk-desktop-picker-install-") as folder:
            root = Path(folder).resolve()
            artifact = root / tart_runner.RUNNER_VERSION
            artifact.write_bytes(b"native fixture")
            artifact.chmod(0o600)
            files = {name: name.encode() for name in desktop_service.PICKER_FILES}
            manifest = {"version": "qk-picker-2", "bundle": "org.queuekeeper.guest-picker",
                        "files": {name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()}}
            bundle = {"manifest": manifest, "data": {name: base64.b64encode(raw).decode() for name, raw in files.items()}}
            recipe = profile("picker")
            recipe["desktop"]["bundle"] = manifest["bundle"]
            recipe.update(runnerVersion=tart_runner.RUNNER_VERSION, runnerPath=tart_runner.GUEST_PATH,
                          runnerSha256=hashlib.sha256(artifact.read_bytes()).hexdigest(), pickerArtifact={"manifest": manifest})
            directory = root / "offline"
            directory.mkdir(mode=0o700)
            with mock.patch.object(tart_desktop_service.tart_picker, "payload", return_value=json.dumps(bundle)):
                approval = tart_desktop_service.build(directory, recipe, artifact, "/approved/python3.14", "c" * 64, "d" * 64)
            contents, config = desktop_install.approved(directory / tart_desktop_service.PAYLOAD, approval["payloadSha256"])
            self.assertEqual(config["pickerManifest"], manifest)
            installed = root / "installed"
            active = False

            def launch(*args, check=True):
                nonlocal active
                if args[0] == "bootstrap":
                    active = True
                elif args[0] == "bootout":
                    active = False
                return active

            options = dict(root=installed, state=root / "state", plist=root / "daemon.plist",
                           owner=os.getuid(), launch=launch, boundary=root)
            before = os.umask(0o077)
            try: desktop_install.install(contents, config, **options)
            finally: os.umask(before)
            executable = installed / "picker.app/Contents/MacOS/qk-picker"
            for folder in (executable.parent, executable.parent.parent, installed): self.assertEqual(folder.stat().st_mode & 0o777, 0o755)
            self.assertEqual(executable.read_bytes(), files["Contents/MacOS/qk-picker"])
            self.assertEqual(executable.stat().st_mode & 0o777, 0o755)
            desktop_install.remove(contents, config, socket=root / "socket", **options)
            self.assertFalse(installed.exists())

    def test_setup_finishes_only_once_the_service_listens(self):
        config = {"python": {"path": "/approved/python3.15"}}
        # A Unix socket's path is limited to about 100 characters.
        with tempfile.TemporaryDirectory(prefix="qk-", dir="/tmp") as folder:
            root = Path(folder).resolve()
            directory = root / "s"
            now = [0]
            listener = socket.socket(socket.AF_UNIX)
            self.addCleanup(listener.close)

            def sleep(seconds):
                now[0] += seconds
                if now[0] == 3:
                    directory.mkdir()
                    listener.bind(str(directory / "control.sock"))

            run = mock.Mock()
            options = dict(root=root, socket=directory, owner=os.getuid(), clock=lambda: now[0], run=run)
            desktop_install.confirm(config, sleep=sleep, **options)
            self.assertEqual(now, [3])
            run.assert_not_called()

    def test_a_service_that_does_not_start_is_refused_with_its_own_reason(self):
        config = {"python": {"path": "/approved/python3.15"}}
        with tempfile.TemporaryDirectory(prefix="qk-desktop-start-") as folder:
            root = Path(folder).resolve()
            directory = root / "socket"
            directory.mkdir()
            (directory / "control.sock").write_text("a file is not a listening service")
            for said, reason in (("unsafe-service-runtime\n", "unsafe-service-runtime"), ("", "unknown"),
                                 ("private detail /path\n", "unknown")):
                now = [0]
                run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, said, ""))
                with self.subTest(said=said), self.assertRaises(desktop_install.NotListening) as refused:
                    desktop_install.confirm(config, root=root, socket=directory, owner=os.getuid(), clock=lambda: now[0],
                                            sleep=lambda seconds: now.__setitem__(0, now[0] + seconds), run=run)
                self.assertEqual(str(refused.exception), reason)
                self.assertEqual(run.call_args.args[0], ["/approved/python3.15", "-I", "-S", str(root / "service.py"), "check"])

    def test_the_service_names_why_it_would_not_start(self):
        with mock.patch.object(os, "geteuid", return_value=501):
            self.assertEqual(desktop_service.check(), "root-service-required")
        with mock.patch.object(os, "geteuid", return_value=0), mock.patch.object(desktop_service, "Journal"):
            for problem, said in ((None, "ready"), (desktop_service.Refused("unsafe-service-runtime"), "unsafe-service-runtime"),
                                  (FileNotFoundError("/private/path"), "service-check-failed")):
                with self.subTest(said=said), mock.patch.object(desktop_service, "configuration", side_effect=problem):
                    self.assertEqual(desktop_service.check(), said)

    def test_bootstrap_materials_pair_and_private_approval(self):
        with tempfile.TemporaryDirectory(prefix="qk-desktop-bootstrap-") as folder:
            root = Path(folder).resolve()
            directory = root / "tart-baselines"
            directory.mkdir()
            artifacts = {}
            for kind, filename in {**tart_bootstrap.FILES, **tart_bootstrap.DESKTOP_FILES}.items():
                path = root / filename
                path.write_bytes(kind.encode())
                path.chmod(0o600)
                artifacts[kind] = {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            path = directory / "fixture-bootstrap.json"
            path.write_text(json.dumps(artifacts))
            path.chmod(0o600)
            approved = tart_bootstrap.approved(root, "fixture")
            staged = root / "staged"
            staged.mkdir()
            tart_bootstrap.stage(approved, staged)
            self.assertEqual((staged / tart_desktop_service.PAYLOAD).read_bytes(), b"desktop-service")
            self.assertIn(tart_desktop_service.INSTALLER, tart_bootstrap.public(approved))
            del artifacts["desktop-installer"]
            path.write_text(json.dumps(artifacts))
            with self.assertRaises(ValueError):
                tart_bootstrap.approved(root, "fixture")
