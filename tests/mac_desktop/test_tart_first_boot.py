"""The optional first-boot helper's credentials stay inside its native UI."""
import hashlib
import os
import pty
import secrets
import select
import termios
import time
from pathlib import Path
import platform
import plistlib
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import host_isolation
from queuekeeper_mac_desktop import tart_first_boot as first_boot, tart_bootstrap


class FirstBoot(unittest.TestCase):
    def test_finder_launcher_refuses_wrong_identity_or_tampered_installer_before_sudo(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            media = directory / "fixture media"
            media.mkdir()
            installer = media / tart_bootstrap.CLI_INSTALLER
            installer.write_bytes(b"reviewed synthetic installer")
            launcher = media / tart_bootstrap.CLI_LAUNCHER
            receipt = directory / "sudo-arguments"
            commands = {"id": 'if [[ $1 == -u ]]; then printf "%s\\n" "$QK_UID"; else printf "%s\\n" "$QK_USER"; fi',
                        "sysctl": 'printf "%s\\n" "$QK_MODEL"',
                        "sudo": f'printf "%s\\n" "$@" > {shlex.quote(str(receipt))}'}
            script = tart_bootstrap.cli_launcher(hashlib.sha256(installer.read_bytes()).hexdigest()).decode()
            script = script.replace("'/Volumes/My Shared Files/bootstrap'", shlex.quote(str(media)))
            for command, location in (("id", "/usr/bin/id"), ("sysctl", "/usr/sbin/sysctl"), ("sudo", "/usr/bin/sudo")):
                stub = host_isolation.executable(directory / command, "#!/bin/bash\n" + commands[command] + "\n")
                script = script.replace(location, shlex.quote(str(stub)))
            host_isolation.executable(launcher, script)
            guest = {"QK_UID": "501", "QK_USER": "qk-admin", "QK_MODEL": "VirtualMac2,1"}
            for changes in ({"QK_UID": "0"}, {"QK_USER": "other"}, {"QK_MODEL": "MacBookPro18,2"}):
                with self.subTest(changes=changes):
                    result = subprocess.run(["/bin/bash", str(launcher)], env={**guest, **changes},
                                            capture_output=True, timeout=host_isolation.stretched(10))
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(receipt.exists())
            installer.write_bytes(b"tampered installer")
            result = subprocess.run(["/bin/bash", str(launcher)], env=guest, capture_output=True,
                                    timeout=host_isolation.stretched(10))
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(receipt.exists())
            installer.write_bytes(b"reviewed synthetic installer")
            result = subprocess.run(["/bin/bash", str(launcher)], env=guest, capture_output=True,
                                    timeout=host_isolation.stretched(10))
            self.assertEqual(result.returncode, 0)
            self.assertEqual(receipt.read_text().splitlines(), ["/bin/bash", str(installer)])

    def approval(self):
        return first_boot.approval({"macOS": "27.2", "appleSilicon": True, "virtualization": True},
                                   {"version": first_boot.TART_VERSION, "runOptions": ["--provisioning-opts"]},
                                   "macos-27.3")

    def test_helper_uses_only_private_signed_source_and_argv_has_no_credentials(self):
        expected = self.approval()
        self.assertEqual(expected["sourceSha256"], hashlib.sha256(first_boot.SOURCE.read_bytes()).hexdigest())
        commands = []

        def command(argv, **options):
            commands.append(argv)
            if "--entitlements" in argv:
                value = plistlib.loads(Path(argv[-2]).read_bytes())
                self.assertEqual(value, {"com.apple.security.virtualization": True})
            if argv[-1] == "/private/materials":
                options["log_path"].write_text("qk-first-boot-stopped-v1\n")
            return 0

        with patch.object(first_boot.processes, "run", side_effect=command):
            with first_boot.built(expected) as helper:
                self.assertEqual(first_boot.run(helper, Path("/private/candidate"), Path("/private/materials")), 0)
                self.assertEqual(commands[-1], [str(helper), "/private/candidate", "/private/materials"])
            self.assertFalse(helper.parent.exists())
        self.assertEqual(len(commands), 4)
        self.assertEqual(commands[2], ["/usr/bin/codesign", "--verify", "--strict", str(helper)])
        with self.assertRaisesRegex(ValueError, "changed after review"):
            with first_boot.built({**expected, "sourceSha256": "a" * 64}): self.fail("built changed helper")

    def test_unsigned_helper_never_runs(self):
        with patch.object(first_boot.processes, "run", side_effect=[0, 1]) as command:
            with self.assertRaisesRegex(ValueError, "build and verify"):
                with first_boot.built(self.approval()): self.fail("unsigned helper was returned")
        self.assertEqual(command.call_count, 2)

    def test_exit_zero_without_guest_shutdown_marker_is_uncertain(self):
        with tempfile.TemporaryDirectory() as temporary:
            executable = Path(temporary) / "first-boot"
            with patch.object(first_boot.processes, "run", return_value=0):
                with self.assertRaises(first_boot.processes.Unconfirmed):
                    first_boot.run(executable, Path("/candidate"), Path("/materials"))

    def test_interruption_needs_explicit_stopped_or_not_started_marker(self):
        with tempfile.TemporaryDirectory() as temporary:
            executable = Path(temporary) / "first-boot"
            for fact in ("qk-first-boot-interrupted-stopped-v1", "qk-first-boot-not-started-v1", ""):
                def interrupt(argv, **options):
                    options["log_path"].write_text(fact + "\n")
                    raise first_boot.processes.Interrupted(15, "fixture interruption")
                with self.subTest(fact=fact), patch.object(first_boot.processes, "run", side_effect=interrupt):
                    if fact:
                        self.assertEqual(first_boot.run(executable, Path("/candidate"), Path("/materials")), 2)
                    else:
                        with self.assertRaises(first_boot.processes.Unconfirmed):
                            first_boot.run(executable, Path("/candidate"), Path("/materials"))

    def test_standard_account_prompt_handles_eof_before_exit_and_never_echoes_secret(self):
        script = (first_boot.SOURCE.parent / "install-cli.sh").read_text().split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        for prompt, expected in ((b"Password: ", 1), (b"Administrator password: ", 0)):
            with self.subTest(prompt=prompt), patch.object(pty, "fork", return_value=(123, 8)), \
                    patch.object(select, "select", return_value=([8], [], [])), \
                    patch.object(os, "read", side_effect=[prompt, b""]), \
                    patch.object(termios, "tcgetattr", return_value=[0, 0, 0, 0]), \
                    patch.object(os, "write") as written, patch.object(os, "close"), \
                    patch.object(os, "waitpid", side_effect=[(0, 0), (0, 0), (123, 0)]), \
                    patch.object(os, "kill") as killed, patch.object(time, "sleep"), \
                    patch.object(secrets, "token_urlsafe", return_value="fixture-secret"), \
                    patch.object(subprocess, "check_output", side_effect=["502", "staff", "NFSHomeDirectory: /Users/qk-test"]):
                if expected:
                    exec(compile(script, "<synthetic guest account>", "exec"), {})
                    written.assert_called_once_with(8, b"fixture-secret\n")
                else:
                    with self.assertRaisesRegex(RuntimeError, "securely"):
                        exec(compile(script, "<synthetic guest account>", "exec"), {})
                    written.assert_not_called()
                killed.assert_not_called()

    def test_native_helper_compiles_refuses_missing_arguments_and_checks_controls(self):
        if int(platform.mac_ver()[0].split(".")[0] or 0) < 27:
            self.skipTest("native first boot requires macOS 27")
        sdk = subprocess.run(["/usr/bin/xcrun", "--sdk", "macosx", "--show-sdk-version"],
                             capture_output=True, text=True, timeout=host_isolation.stretched(30))
        if sdk.returncode or int(sdk.stdout.split(".")[0]) < 27:
            self.skipTest("native first boot requires the macOS 27 SDK")
        with tempfile.TemporaryDirectory() as temporary:
            helper = Path(temporary) / "first-boot"
            subprocess.run(["/usr/bin/swiftc", "-target", "arm64-apple-macos27.0", str(first_boot.SOURCE),
                            "-o", str(helper)], capture_output=True, check=True, timeout=host_isolation.stretched(120))
            result = subprocess.run([str(helper)], capture_output=True, timeout=host_isolation.stretched(10))
            self.assertEqual(result.returncode, 2)
            self.assertFalse(result.stdout)
            subprocess.run(["/usr/bin/swiftc", "-D", "QK_TEST_FIRST_BOOT_CONTROLS", "-target",
                            "arm64-apple-macos27.0", str(first_boot.SOURCE), "-o", str(helper)],
                           capture_output=True, check=True, timeout=host_isolation.stretched(120))
            result = subprocess.run([str(helper)], capture_output=True, timeout=host_isolation.stretched(10))
            self.assertEqual(result.returncode, 0)
            self.assertFalse(result.stdout)
            self.assertFalse(result.stderr)
