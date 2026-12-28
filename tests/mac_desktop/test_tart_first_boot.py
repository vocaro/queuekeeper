"""The optional first-boot helper's credentials stay inside its native UI."""
import hashlib
import os
import pty
import select
import termios
import time
from pathlib import Path
import platform
import plistlib
import shlex
import stat
import subprocess
import tempfile
import sys
import unittest
from unittest.mock import MagicMock, patch

import host_isolation
from queuekeeper_mac_desktop import tart_first_boot as first_boot, tart_bootstrap, tart_guest_copy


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
            primed = directory / "sudo-input"
            status = directory / "status"
            status.mkdir()
            commands = {"id": 'if [[ $1 == -u ]]; then printf "%s\\n" "$QK_UID"; else printf "%s\\n" "$QK_USER"; fi',
                        "sysctl": 'printf "%s\\n" "$QK_MODEL"',
                        "sudo": f'if [[ $1 == -S ]]; then cat > {shlex.quote(str(primed))}; exit "$QK_PRIMED"; fi\n'
                                f'printf "%s\\n" "$@" > {shlex.quote(str(receipt))}'}
            script = tart_bootstrap.cli_launcher(hashlib.sha256(installer.read_bytes()).hexdigest()).decode()
            script = script.replace("'/Volumes/My Shared Files/bootstrap'", shlex.quote(str(media)))
            script = script.replace("'/Volumes/My Shared Files/status'", shlex.quote(str(status)))
            for command, location in (("id", "/usr/bin/id"), ("sysctl", "/usr/sbin/sysctl"), ("sudo", "/usr/bin/sudo")):
                stub = host_isolation.executable(directory / command, "#!/bin/bash\n" + commands[command] + "\n")
                script = script.replace(location, shlex.quote(str(stub)))
            host_isolation.executable(launcher, script)
            guest = {"QK_UID": "501", "QK_USER": "qk-admin", "QK_MODEL": "VirtualMac2,1", "QK_PRIMED": "0"}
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
            self.assertFalse(receipt.exists() or primed.exists() or list(status.iterdir()))
            installer.write_bytes(b"reviewed synthetic installer")
            # A setup password that no longer works leaves the ordinary question to sudo.
            for works in ("0", "1"):
                receipt.unlink(missing_ok=True)
                result = subprocess.run(["/bin/bash", str(launcher)], env={**guest, "QK_PRIMED": works}, capture_output=True,
                                        timeout=host_isolation.stretched(10))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(receipt.read_text().splitlines(), ["/bin/bash", str(installer)])
            self.assertEqual(primed.read_text(), tart_bootstrap.SETUP_PASSWORD + "\n")
            self.assertIn(f'setupPassword = "{tart_bootstrap.SETUP_PASSWORD}"', first_boot.SOURCE.read_text())
            self.assertEqual([p.name for p in status.iterdir()], ["launched"])
            status.joinpath("launched").unlink()
            status.rmdir()
            result = subprocess.run(["/bin/bash", str(launcher)], env=guest, capture_output=True,
                                    timeout=host_isolation.stretched(10))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(status.exists())

    def test_xip_progress_reports_real_exit_and_waits_on_interrupt(self):
        source = (first_boot.SOURCE.parent / "install-cli.sh").read_text()
        program = source.split("<<'QK_XIP_PY'\n", 1)[1].split("\nQK_XIP_PY", 1)[0]
        for outcomes, expected, message in (
            ([subprocess.TimeoutExpired("xip", 20), 0], 0, "completed (exit status 0"),
            ([subprocess.TimeoutExpired("xip", 20), 7], 7, "failed (exit status 7"),
            ([KeyboardInterrupt(), 0], 130, "interrupted"),
        ):
            with self.subTest(expected=expected):
                child = MagicMock()
                child.__enter__.return_value = child
                child.pid = 123
                child.wait.side_effect = outcomes
                with patch.object(sys, "argv", ["", "/fixture/Xcode.xip"]), \
                     patch("subprocess.Popen", return_value=child) as launch, \
                     patch("signal.signal"), patch("os.killpg") as kill, \
                     patch("time.monotonic", side_effect=[0, 20, 21]), \
                     patch("builtins.print") as output:
                    with self.assertRaises(SystemExit) as result:
                        exec(program, {})
                self.assertEqual(result.exception.code, expected)
                launch.assert_called_once_with(["/usr/bin/xip", "--expand", "/fixture/Xcode.xip"], start_new_session=True)
                messages = " ".join(call.args[0] for call in output.call_args_list)
                self.assertIn(message, messages)
                if expected == 130:
                    kill.assert_called_once()
                else:
                    self.assertIn("20 s elapsed", messages)
                    kill.assert_not_called()
                self.assertEqual(child.wait.call_count, 2)

    def approval(self):
        return first_boot.approval({"macOS": "27.2", "appleSilicon": True, "virtualization": True},
                                   {"version": first_boot.TART_VERSION, "runOptions": ["--provisioning-opts"]},
                                   "macos-27.3")

    def test_helper_uses_only_private_signed_source_and_argv_has_no_credentials(self):
        expected = self.approval()
        self.assertEqual(expected["sourceSha256"], hashlib.sha256(first_boot.SOURCE.read_bytes() + b"\0" + first_boot.COPY_WIRE.read_bytes()).hexdigest())
        commands = []

        def command(argv, **options):
            commands.append(argv)
            if "--entitlements" in argv:
                value = plistlib.loads(Path(argv[-2]).read_bytes())
                self.assertEqual(value, {"com.apple.security.virtualization": True})
            if "/private/materials" in argv:
                self.assertEqual(stat.S_IMODE(Path(argv[-1]).stat().st_mode), 0o700)
                self.assertEqual(list(Path(argv[-1]).iterdir()), [])
                options["log_path"].write_text("qk-first-boot-stopped-v1\n")
            return 0

        with patch.object(first_boot.processes, "run", side_effect=command):
            with first_boot.built(expected) as helper:
                self.assertEqual(first_boot.run(helper, Path("/private/candidate"), Path("/private/materials")), 0)
                self.assertEqual(commands[-1], [str(helper), "/private/candidate", "/private/materials", str(helper.parent / "status")])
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

    def test_a_limit_that_ends_the_boot_says_that_nobody_answered_and_what_was_needed(self):
        stopped, waits = "qk-first-boot-interrupted-stopped-v1", "qk-first-boot-waiting-{}-v1"
        source = first_boot.SOURCE.read_text()
        named = source.split("enum Need: String, CaseIterable { case ", 1)[1].split(" }", 1)[0]
        self.assertEqual(named.split(", "), list(first_boot.NEEDS))
        self.assertIn(f"static let limit: TimeInterval = {first_boot.PERSON_LIMIT}\n", source)
        self.assertIn('print("qk-first-boot-waiting-\\(wait.need.rawValue)-v1")', source)
        with tempfile.TemporaryDirectory() as temporary:
            executable = Path(temporary) / "first-boot"
            def boot(lines, outcome):
                def run(argv, **options):
                    options["log_path"].write_text("\n".join(lines) + "\n")
                    if isinstance(outcome, Exception): raise outcome
                    return outcome
                with patch.object(first_boot.processes, "run", side_effect=run):
                    return first_boot.run(executable, Path("/candidate"), Path("/materials"))
            timed_out = first_boot.processes.TimedOut("fixture limit")
            for name, words in first_boot.NEEDS.items():
                with self.subTest(need=name):
                    with self.assertRaisesRegex(ValueError, "nobody answered for 15 minutes.*the VM is stopped") as ended:
                        boot([waits.format(name), stopped], 2)
                    self.assertIn(words, str(ended.exception))
                    with self.assertRaisesRegex(ValueError, "limit of 115 minutes.*the VM is stopped") as ended:
                        boot([waits.format(name), stopped], timed_out)
                    self.assertIn(words, str(ended.exception))
                    # Without proof of a stop the Mac stays reserved, and the reason is still said.
                    for outcome in (3, timed_out, first_boot.processes.Unconfirmed("private detail")):
                        with self.assertRaises(first_boot.processes.Unconfirmed) as uncertain:
                            boot([waits.format(name)], outcome)
                        self.assertIn(words, str(uncertain.exception))
                        self.assertNotIn("private detail", str(uncertain.exception))
            with self.assertRaisesRegex(ValueError, "limit of 115 minutes; the VM is stopped"):
                boot([stopped], timed_out)
            # The operator's own cancellation is not an unanswered question.
            self.assertEqual(boot([waits.format("consent"), stopped],
                                  first_boot.processes.Interrupted(2, "fixture interruption")), 2)
            self.assertEqual(boot([waits.format("unknown"), stopped], 2), 2)

    def test_standard_account_prompt_handles_eof_before_exit_and_never_echoes_secret(self):
        script = (first_boot.SOURCE.parent / "install-cli.sh").read_text().split("<<'PY'\n", 1)[1].split("# Begin account creation", 1)[0]
        namespace = {}
        exec(compile(script, "<synthetic guest account>", "exec"), namespace)
        invoke = namespace["secure_prompt"]
        for prompt, echo, status, expected in ((b"Password: ", 0, 0, None),
                                                  (b"Password for new user: ", 0, 0, None),
                                                  (b"Changing password for qk-test.\r\nNew password:", 0, 0, None),
                                                  (b"\r\nRetype new password:", 0, 0, None),
                                                  (b"Enter password for qk-admin :", 0, 0, "no recognized"),
                                                  (b"Administrator password: ", 0, 0, "no recognized"),
                                                  (b"Password: ", termios.ECHO, 0, "no recognized"),
                                                  (b"Password: ", 0, 256, "command failed")):
            with self.subTest(prompt=prompt, echo=echo, status=status), patch.object(pty, "fork", return_value=(123, 8)), \
                    patch.object(select, "select", return_value=([8], [], [])), \
                    patch.object(os, "read", side_effect=[prompt, b""]), \
                    patch.object(termios, "tcgetattr", return_value=[0, 0, 0, echo]), \
                    patch.object(os, "write") as written, patch.object(os, "close"), \
                    patch.object(os, "waitpid", side_effect=[(0, 0), (123, status)]), \
                    patch.object(os, "killpg") as killed, patch.object(time, "sleep"):
                if expected:
                    with self.assertRaisesRegex(RuntimeError, expected):
                        invoke(["fixture-command"], b"fixture-secret", 2, "Fixture")
                else:
                    invoke(["fixture-command"], b"fixture-secret", 2, "Fixture")
                if expected == "no recognized":
                    written.assert_not_called()
                else:
                    written.assert_called_once_with(8, b"fixture-secret\n")
                killed.assert_not_called()
        with patch.object(pty, "fork", return_value=(123, 8)), \
                patch.object(time, "monotonic", side_effect=[0, 301, 301]), \
                patch.object(os, "waitpid", return_value=(123, 0)), patch.object(os, "close"), \
                patch.object(os, "killpg") as killed, patch.object(os, "write") as written:
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                invoke(["fixture-command"], b"fixture-secret", 2, "Fixture")
            written.assert_not_called()
            killed.assert_called_once()

    def test_automatic_sign_in_writes_what_macos_reads_for_root_alone(self):
        script = (first_boot.SOURCE.parent / "install-cli.sh").read_text().split("<<'PY'\n", 1)[1].split("# Begin account creation", 1)[0]
        real_open, real_unlink, real_replace = os.open, os.unlink, os.replace
        for password in (b"abcd-efgh", b"abcd-efgh-jk"):
            with self.subTest(length=len(password)), tempfile.TemporaryDirectory() as temporary:
                namespace, root = {}, Path(temporary)
                exec(compile(script, "<synthetic guest account>", "exec"), namespace)
                def moved(path): return str(root / Path(path).name)
                (root / "kcpassword.qk").write_text("an interrupted attempt")
                (root / "kcpassword").write_text("an earlier password")
                with patch.object(os, "open", side_effect=lambda path, *rest: real_open(moved(path), *rest)), \
                        patch.object(os, "unlink", side_effect=lambda path: real_unlink(moved(path))), \
                        patch.object(os, "replace", side_effect=lambda old, new: real_replace(moved(old), moved(new))), \
                        patch.object(namespace["subprocess"], "run") as run:
                    namespace["automatic_login"](password)
                    written = root / "kcpassword"
                    self.assertEqual(written.stat().st_mode & 0o777, 0o600)
                    self.assertFalse((root / "kcpassword.qk").exists())
                    key, kept = bytes.fromhex("7d895223d2bcddeaa3b91f"), written.read_bytes()
                    plain = bytes(byte ^ key[index % 11] for index, byte in enumerate(kept))
                    self.assertEqual((plain.rstrip(b"\0"), len(kept) % 12), (password, 0))
                    self.assertGreater(len(kept), len(password))
                    self.assertEqual(run.call_args.args[0], ["/usr/bin/defaults", "write",
                                     "/Library/Preferences/com.apple.loginwindow", "autoLoginUser", "qk-test"])
                    self.assertNotIn(password.decode(), str(run.call_args))
                    run.side_effect = OSError(password.decode())
                    with self.assertRaisesRegex(RuntimeError, "could not be written") as refused: namespace["automatic_login"](password)
                    self.assertNotIn(password.decode(), str(refused.exception))

    def test_offline_recovery_keeps_toolchain_and_requires_authenticated_standard_account(self):
        self.offline_recovery(desktop=False)

    def test_desktop_bootstrap_installs_only_reviewed_service_before_rotation(self):
        self.offline_recovery(desktop=True)

    def test_desktop_framework_permissions_repair_covers_the_whole_version_and_is_idempotent(self):
        repair = self.framework_repair()
        with tempfile.TemporaryDirectory() as temporary:
            root, python = self.framework_fixture(temporary)
            versions, version, bin_directory = reversed(python.parents[:3])
            library = version / 'lib/python3.15'
            library.mkdir(parents=True)
            module = library / 'module.py'
            module.write_text('')
            module.chmod(0o664)
            outside = root / 'outside'
            outside.write_text('')
            outside.chmod(0o664)
            (version / 'link').symlink_to(outside)
            other = versions / '3.14'
            other.mkdir()
            for directory, mode in ((other, 0o775), (library, 0o2775), (library.parent, 0o775), (versions, 0o775),
                                    (version, 0o753), (bin_directory, 0o777)):
                directory.chmod(mode)
            python.chmod(python.stat().st_mode | stat.S_IWGRP)
            digest = hashlib.sha256(python.read_bytes()).hexdigest()
            for _ in range(2):
                repair(python, digest, root, os.getuid())
                self.assertEqual([stat.S_IMODE(p.stat().st_mode) for p in
                                  (versions, version, bin_directory, library.parent, library, module, python)],
                                 [0o755, 0o751, 0o755, 0o755, 0o2755, 0o644, 0o755])
                # A link's target and another version are not this package's to change.
                self.assertEqual([stat.S_IMODE(p.stat().st_mode) for p in (outside, other)], [0o664, 0o775])

    def test_desktop_framework_permissions_repair_refuses_untrusted_objects_before_chmod(self):
        repair = self.framework_repair()
        for problem in ('parent-mode', 'directory-link', 'executable-link', 'hard-link',
                        'wrong-owner', 'digest', 'special-file'):
            with self.subTest(problem=problem), tempfile.TemporaryDirectory() as temporary:
                root, python = self.framework_fixture(temporary)
                versions = python.parents[2]
                versions.chmod(versions.stat().st_mode | stat.S_IWGRP)
                digest = hashlib.sha256(python.read_bytes()).hexdigest()
                uid = os.getuid()
                if problem == 'parent-mode':
                    versions.parent.chmod(versions.parent.stat().st_mode | stat.S_IWGRP)
                elif problem == 'directory-link':
                    target = python.parent.with_name('actual-bin')
                    python.parent.rename(target)
                    python.parent.symlink_to(target, target_is_directory=True)
                elif problem == 'executable-link':
                    target = python.with_name('actual-python')
                    python.rename(target)
                    python.symlink_to(target)
                elif problem == 'hard-link':
                    os.link(python, python.with_name('another-python'))
                elif problem == 'wrong-owner':
                    uid += 1
                elif problem == 'special-file':
                    os.mkfifo(python.parents[1] / 'pipe')
                else:
                    python.chmod(python.stat().st_mode | stat.S_IWGRP)
                    digest = '0' * 64
                with self.assertRaises((AssertionError, OSError)):
                    repair(python, digest, root, uid)
                self.assertEqual(stat.S_IMODE(versions.stat().st_mode), 0o775)
                if problem == 'digest':
                    self.assertEqual(stat.S_IMODE(python.stat().st_mode), 0o775)

    def test_desktop_framework_permissions_repair_ignores_alternate_interpreter_paths(self):
        repair = self.framework_repair()
        with tempfile.TemporaryDirectory() as temporary:
            root, python = self.framework_fixture(temporary)
            versions = python.parents[2]
            versions.chmod(versions.stat().st_mode | stat.S_IWGRP)
            alternate = python.with_name('python3')
            python.rename(alternate)
            digest = hashlib.sha256(alternate.read_bytes()).hexdigest()
            repair(alternate, digest, root, os.getuid())
            self.assertEqual(stat.S_IMODE(versions.stat().st_mode), 0o775)

    @staticmethod
    def framework_repair():
        source = (first_boot.SOURCE.parent / 'install-cli.sh').read_text()
        program = source.split("<<'DESKTOP_PY'\n", 1)[1].split('\npayload =', 1)[0]
        namespace = {}
        exec(compile(program, '<synthetic guest framework>', 'exec'), namespace)
        return namespace['repair_python_framework']

    @staticmethod
    def framework_fixture(temporary):
        root = Path(temporary).resolve()
        python = root / 'Library/Frameworks/Python.framework/Versions/3.15/bin/python3.15'
        python.parent.mkdir(parents=True)
        mode = 0o755
        for directory in python.parents:
            if directory == root:
                break
            directory.chmod(mode)
        host_isolation.executable(python, '#!/bin/sh\nexit 0\n')
        return root, python

    def test_desktop_password_comes_from_the_private_share_and_is_never_quoted(self):
        source = (first_boot.SOURCE.parent / "install-cli.sh").read_text().split("<<'PY'\n", 1)[1].split("# Begin account creation", 1)[0]
        with tempfile.TemporaryDirectory() as temporary:
            shared = Path(temporary) / tart_bootstrap.DESKTOP_PASSWORD
            self.assertIn("/Volumes/My Shared Files/bootstrap/" + shared.name, source)
            namespace = {}
            exec(compile(source.replace("/Volumes/My Shared Files/bootstrap", temporary), "<synthetic guest account>", "exec"), namespace)
            read = namespace["desktop_password"]
            with self.assertRaisesRegex(RuntimeError, "unavailable"): read()
            shared.write_text("abcd-efgh-jkmn-pqrs\n")
            self.assertEqual(read(), b"abcd-efgh-jkmn-pqrs")
            shared.write_text("abcd-efgh\n")
            self.assertEqual(read(), b"abcd-efgh")
            for value in ("short\n", "abcd-efgh-jkmn-pqrs", "abcd-efgh-jkmn-pqrs\nmore\n"):
                shared.write_text(value)
                with self.subTest(value=value), self.assertRaises(RuntimeError) as refused: read()
                self.assertNotIn(value.strip(), str(refused.exception))

    def test_an_unaccepted_license_refuses_before_any_installation(self):
        self.offline_recovery(False, accepted=False)

    def offline_recovery(self, desktop, accepted=True):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            media = root / 'media'
            media.mkdir()
            account = root / 'account-created'
            log = root / 'operations'
            home = root / 'home'
            journal = root / 'journal'
            xcode = root / 'Xcode.app'
            agent = root / 'Queuekeeper' / 'tart-guest-agent'
            daemon = root / 'LaunchDaemons' / tart_bootstrap.DAEMON_NAME
            daemon.parent.mkdir()
            for file in (*tart_bootstrap.FILES.values(), tart_bootstrap.DAEMON_NAME, tart_bootstrap.ROTATION_SOURCE):
                (media / file).write_text('fixture ' + file)
            (media / tart_bootstrap.ROTATION_GENERATION).write_text('f' * 64 + '\n')
            (media / tart_bootstrap.AUTO_LOGIN_MARKER).write_bytes(tart_bootstrap.AUTO_LOGIN_BYTES)
            if desktop:
                (media / tart_bootstrap.DESKTOP_FIRST_BOOT).write_bytes(tart_bootstrap.DESKTOP_FIRST_BOOT_BYTES)
                for name in tart_bootstrap.DESKTOP_FILES.values():
                    (media / name).write_text('synthetic protected artifact')
            files = {p.name: {'sha256': hashlib.sha256(p.read_bytes()).hexdigest(), 'size': p.stat().st_size} for p in media.iterdir()}
            script = tart_bootstrap.cli_installer(files, license_accepted=accepted).decode()
            if desktop: (media / tart_bootstrap.ADMIN_PASSWORD).write_text('abcd-efgh-jkmn-pqrs\n')
            installer = media / tart_bootstrap.CLI_INSTALLER
            # Every account, privilege, system installation and shutdown operation
            # is replaced with a checked executable in this private fixture.
            fixture = r'''#!/usr/bin/env python3
import os, pathlib, shutil, stat, subprocess, sys
r = pathlib.Path(os.environ['FIXTURE'])
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
account = r/'account-created'
with (r/'operations').open('a') as out: out.write(name + ' ' + ' '.join(args) + '\n')
if name == 'id':
    if args == ['-u']: print(0)
    elif args == ['-u','qk-admin']: print(501)
    elif args == ['-Gn','qk-admin']: print('staff admin')
    elif not account.exists(): sys.exit(1)
    elif args == ['-u','qk-test']: print(502)
    elif args == ['-g','qk-test']: print(20)
    elif args == ['-Gn','qk-test']: print(os.environ.get('FIXTURE_GROUPS','staff everyone localaccounts'))
    else: print('fixture account')
elif name == 'dscl':
    if '-list' in args: print('qk-admin' + ('\nqk-test' if account.exists() else ''))
    elif 'NFSHomeDirectory' in args: print('NFSHomeDirectory: ' + str(r/'home'))
    elif 'UniqueID' in args: print('UniqueID: 502')
    elif 'PrimaryGroupID' in args: print('PrimaryGroupID: 20')
    elif 'UserShell' in args: print('UserShell: /bin/zsh')
    else: print('GeneratedUID: ' + ('11111111-1111-1111-1111-111111111111' if 'qk-admin' in args[2] else os.environ.get('FIXTURE_ACCOUNT_GUID','22222222-2222-2222-2222-222222222222')))
elif name == 'sysctl': print('VirtualMac2,1')
elif name == 'ioreg': print('"IOPlatformUUID" = "' + os.environ.get('FIXTURE_VM','33333333-3333-3333-3333-333333333333') + '"')
elif name == 'stat':
    p = pathlib.Path(args[-1]); info = p.stat(); mode = oct(stat.S_IMODE(info.st_mode))[2:]
    if args[1] == '%u': print(502 if p == r/'home' else 0)
    elif args[1] == '%u:%Lp': print('0:' + mode)
    elif args[1] == '%u:%Lp:%l': print('0:' + mode + ':1')
    elif args[1] == '%u:%g:%Lp:%l': print('0:0:' + mode + ':1')
    elif args[1] == '%u:%g:%Lp': print('0:0:' + mode)
    else: sys.exit(2)
elif name == 'pkgutil': print('Python Software Foundation')
elif name == 'xip':
    p = pathlib.Path.cwd()/'Xcode.app/Contents/Developer/usr/bin/xcodebuild'; p.parent.mkdir(parents=True)
    shutil.copy2(r/'stubs/xcodebuild',p)
    (pathlib.Path.cwd()/'Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk').mkdir(parents=True)
elif name == 'python3':
    if len(args) >= 3 and args[-3] == '-' and pathlib.Path(args[-2]).name == 'desktop-service.json':
        sys.stdin.read()
        if args[-1] != '502': sys.exit(2)
        print(r/'stubs/desktop-python')
    elif len(args) >= 2 and args[-2] == '-':
        sys.stdin.read()
        sys.exit(subprocess.call([str(r/'stubs/xip'), '--expand', args[-1]]))
    if args[-1] == '-':
        sys.stdin.read()
        step = os.environ['QK_ACCOUNT_STEP']
        with (r/'account-steps').open('a') as out: out.write(step + '\n')
        if step == 'autologin':
            if os.environ.get('FIXTURE_AUTOLOGIN_SET') == 'no': sys.exit(1)
            (r/'auto-login-test').touch()
            sys.exit(0)
        if step == 'create' and os.environ.get('FIXTURE_CREATE_ACCOUNT','yes') == 'yes': account.touch()
        sys.exit(int(os.environ.get('FIXTURE_' + step.upper(), '1')))
elif name == 'desktop-python':
    assert args[:2] == ['-I','-S'] and pathlib.Path(args[2]).name == 'install-desktop.py' and args[3]=='install'
    assert pathlib.Path(args[4]).name == 'desktop-service.json'
    if os.environ.get('FIXTURE_DESKTOP_FAIL') == 'yes': sys.exit(2)
elif name == 'xcodebuild':
    if args[0] == '-license' and os.environ.get('FIXTURE_LICENSE_FAIL') == 'yes': sys.exit(2)
    if args == ['-runFirstLaunch'] and os.environ.get('FIXTURE_FIRST_LAUNCH_FAIL') == 'yes': sys.exit(2)
    if args == ['-checkFirstLaunchStatus'] and os.environ.get('FIXTURE_FIRST_LAUNCH_UNCONFIRMED') == 'yes': sys.exit(2)
elif name == 'codesign':
    if '--deep' in args:
        assert '--verify' in args and '--strict' in args
        assert args[args.index('-R')+1] == '=anchor apple and identifier "com.apple.dt.Xcode"'
        if os.environ.get('FIXTURE_XCODE_SIGNATURE_FAIL') == 'yes': sys.exit(2)
elif name == 'swiftc':
    assert args[:2] == ['-sdk', str(r/'Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk')]
    assert args[2] == '-module-cache-path' and pathlib.Path(args[3]).is_dir()
    assert pathlib.Path(args[4]).name == 'rotate-admin.swift' and args[5] == '-o'
    if os.environ.get('FIXTURE_ROTATION_COMPILE_FAIL') == 'yes': sys.exit(2)
    shutil.copy2(r/'stubs/rotate-admin', pathlib.Path(args[-1]))
elif name == 'rotate-admin':
    if os.environ.get('FIXTURE_ROTATION_FAIL') == 'yes': sys.exit(2)
    if (r/'media/qk-admin-password').exists():
        assert args[1:] == ['kept'] and sys.stdin.read() == 'abcd-efgh-jkmn-pqrs\n'
    else: assert len(args) == 1
    if os.environ.get('FIXTURE_AUTOLOGIN_AFTER_ROTATION') == 'yes':
        (r/'auto-login-off').unlink()
        (r/'auto-login-test').unlink(missing_ok=True)
    print('qk-admin-rotation-verified-v1')
elif name == 'sysadminctl':
    assert args[0] == '-autologin'
    state = r/'auto-login-off'
    if args[1] == 'off':
        if os.environ.get('FIXTURE_AUTOLOGIN_FAIL') == 'yes': sys.exit(2)
        state.touch()
        (r/'auto-login-test').unlink(missing_ok=True)
    else:
        assert args[1] == 'status'
        if os.environ.get('FIXTURE_AUTOLOGIN_UNKNOWN') == 'yes': print('unavailable', file=sys.stderr)
        elif (r/'auto-login-test').exists(): print('Automatic login user: qk-test', file=sys.stderr)
        else: print('Automatic login is ' + ('OFF' if state.exists() else 'ON'), file=sys.stderr)
elif name == 'sudo': sys.exit(0 if os.environ.get('FIXTURE_AUTH') == 'yes' else 1)
elif name == 'createhomedir': (r/'home').mkdir(exist_ok=True)
elif name == 'install':
    p=pathlib.Path(args[-1]); mode=int(args[args.index('-m')+1],8)
    if '-d' in args: p.mkdir(parents=True,exist_ok=True)
    else: shutil.copyfile(args[-2],p)
    p.chmod(mode)
elif name == 'launchctl':
    if args[0] == 'bootstrap':
        if os.environ.get('FIXTURE_BOOTSTRAP_FAIL') == 'yes': sys.exit(1)
        (r/'loaded').touch()
    else: sys.exit(0 if (r/'loaded').exists() else 1)
'''
            stubs = root / 'stubs'
            stubs.mkdir()
            replacements = {
                '/usr/bin/id': 'id', '/usr/bin/dscl': 'dscl', '/usr/sbin/sysadminctl': 'sysadminctl', '/usr/sbin/sysctl': 'sysctl', '/usr/sbin/ioreg': 'ioreg',
                '/usr/bin/stat': 'stat', '/usr/sbin/pkgutil': 'pkgutil', '/usr/sbin/installer': 'installer',
                '/usr/bin/xip': 'xip', '/usr/local/bin/python3': 'python3', '/usr/bin/sudo': 'sudo',
                '/usr/sbin/createhomedir': 'createhomedir', '/usr/bin/codesign': 'codesign', '/usr/bin/install': 'install',
                '/bin/launchctl': 'launchctl', '/sbin/shutdown': 'shutdown', '/usr/bin/su': 'su',
                '/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc': 'swiftc',
            }
            for name in {*replacements.values(), 'xcodebuild', 'rotate-admin', 'desktop-python'}:
                host_isolation.executable(stubs / name, fixture.replace('#!/usr/bin/env python3', '#!' + sys.executable, 1))
            for original, name in sorted(replacements.items(), key=lambda pair: -len(pair[0])):
                script = script.replace(original, str(stubs / name))
            status = root / 'status'
            status.mkdir()
            steps = root / 'account-steps'
            for original, substitute in (('/Volumes/My Shared Files/bootstrap', str(media)),
                                          ('/Volumes/My Shared Files/status', str(status)),
                                          ('/var/db/queuekeeper-cli-bootstrap', str(journal)),
                                          ('/Applications/Xcode.app', str(xcode)), ('/Users/qk-test', str(home)),
                                          ('/Library/Application Support/Queuekeeper', str(agent.parent)),
                                          ('/Library/LaunchDaemons', str(daemon.parent)),
                                          ('/private/tmp/qk-cli-xcode.XXXXXXXX', str(root / 'xcode.XXXXXXXX')),
                                          ('/private/tmp/qk-cli-rotation.XXXXXXXX', str(root / 'rotation.XXXXXXXX'))):
                script = script.replace(original, substitute)
            script = script.replace('/dev/tty', str(root / 'choice'))
            installer.write_text(script)
            def run(*arguments, **changes):
                (root / 'choice').write_text(changes.pop('FIXTURE_CHOICE', '2') + '\n')
                return subprocess.run(['/bin/bash', str(installer), *arguments],
                                      env={**os.environ, 'FIXTURE': str(root), 'SUDO_USER': 'qk-admin', 'SUDO_UID': '501', **changes},
                                      capture_output=True, text=True, timeout=host_isolation.stretched(30))
            if not accepted:
                refused = run(FIXTURE_CHOICE='1')
                self.assertEqual(refused.returncode, 2)
                self.assertIn('has not accepted the license', refused.stderr)
                self.assertFalse(journal.exists() or xcode.exists())
                self.assertNotIn('xcodebuild', log.read_text())
                return
            def signals():
                """What the guest told the window since the last call, in order."""
                told = sorted(status.iterdir(), key=lambda path: path.stat().st_mtime_ns)
                for path in told: path.unlink()
                return [path.name for path in told]
            self.assertNotEqual(run('--resume-standard-account', FIXTURE_AUTH='yes').returncode, 0)
            account.touch()
            self.assertNotEqual(run().returncode, 0)
            self.assertFalse(journal.exists())
            account.unlink()
            (root / 'auto-login-off').unlink(missing_ok=True)
            denied = run(FIXTURE_AUTOLOGIN_FAIL='yes')
            self.assertNotEqual(denied.returncode, 0, denied.stderr)
            self.assertFalse(journal.exists())
            denied = run(FIXTURE_AUTOLOGIN_UNKNOWN='yes')
            self.assertNotEqual(denied.returncode, 0, denied.stderr)
            self.assertFalse(journal.exists())
            interrupted = run(FIXTURE_LICENSE_FAIL='yes')
            self.assertNotEqual(interrupted.returncode, 0, interrupted.stderr)
            self.assertEqual((journal / 'state').read_text().strip(), 'license-ready')
            self.assertTrue(xcode.is_dir())
            self.assertFalse(account.exists())
            signals()
            self.assertNotEqual(run(FIXTURE_CHOICE='2').returncode, 0)
            # The question is named before it is asked, and its answer ends that wait.
            self.assertEqual(signals(), ['choice', 'working', 'refused'])
            # An unanswered one stays the last thing said, for the window to end by its limit.
            (root / 'choice').unlink()
            os.mkfifo(root / 'choice')
            with subprocess.Popen(['/bin/bash', str(installer)], start_new_session=True, stdout=subprocess.PIPE,
                                  env={**os.environ, 'FIXTURE': str(root), 'SUDO_USER': 'qk-admin', 'SUDO_UID': '501'},
                                  stderr=subprocess.DEVNULL) as unanswered:
                try:
                    deadline = time.monotonic() + host_isolation.stretched(30)
                    while not (status / 'choice').exists() and time.monotonic() < deadline: time.sleep(0.05)
                    self.assertEqual(signals(), ['working', 'choice'])
                    self.assertIsNone(unanswered.poll())
                finally: os.killpg(unanswered.pid, 9)
            (journal / 'active').rmdir()
            (root / 'choice').unlink()
            self.assertNotEqual(run('--resume-standard-account').returncode, 0)
            self.assertNotEqual(run(FIXTURE_CHOICE='1', FIXTURE_XCODE_SIGNATURE_FAIL='yes').returncode, 0)
            self.assertNotEqual(run(FIXTURE_CHOICE='1', FIXTURE_FIRST_LAUNCH_FAIL='yes').returncode, 0)
            self.assertEqual((journal / 'state').read_text().strip(), 'license-ready')
            self.assertNotEqual(run(FIXTURE_CHOICE='1', FIXTURE_FIRST_LAUNCH_UNCONFIRMED='yes').returncode, 0)
            self.assertEqual((journal / 'state').read_text().strip(), 'license-ready')
            self.assertFalse(account.exists())
            first = run(FIXTURE_CHOICE='1', FIXTURE_CREATE_ACCOUNT='no')
            self.assertNotEqual(first.returncode, 0, first.stderr)
            self.assertFalse(account.exists(), first.stderr)
            self.assertEqual((journal / 'state').read_text().strip(), 'tools-ready')
            self.assertNotEqual(run('--resume-standard-account', FIXTURE_AUTH='yes').returncode, 0)
            (journal / 'active').mkdir()
            signals()
            self.assertNotEqual(run('--resume').returncode, 0)
            self.assertEqual(signals(), ['working', 'refused'])
            (journal / 'active').rmdir()
            # An unanswered permission prompt is asked again, a bounded number of times and without a traceback.
            steps.unlink()
            unanswered = run(FIXTURE_CREATE_ACCOUNT='no', FIXTURE_CREATE='3')
            self.assertNotEqual(unanswered.returncode, 0)
            self.assertEqual(steps.read_text().split(), ['create'] * 3)
            self.assertIn('reopen this launcher to try again', unanswered.stderr)
            # A run cut short after the record appeared sets its password, once its identity is checked.
            steps.unlink()
            retry = run(FIXTURE_CREATE='3')
            self.assertNotEqual(retry.returncode, 0, retry.stderr)
            self.assertEqual(steps.read_text().split(), ['create', 'password'])
            started = journal / 'account-started'
            self.assertNotEqual(run(FIXTURE_GROUPS='staff admin', FIXTURE_PASSWORD='0').returncode, 0)
            self.assertEqual(steps.read_text().split(), ['create', 'password'])
            # With no question asked, the repaired account carries the setup to its next phase.
            repaired = run(FIXTURE_PASSWORD='0', FIXTURE_ROTATION_COMPILE_FAIL='yes')
            self.assertIn('could not compile', repaired.stderr)
            self.assertEqual((journal / 'state').read_text().strip(), 'account-ready')
            signals()
            # Put the synthetic checkpoint back for the operator's own route below.
            (journal / 'state').write_text('tools-ready\n')
            (journal / 'account').unlink()
            home.rmdir()
            steps.write_text('create password')
            # Without this installer's own mark an existing account is never touched.
            started.unlink()
            self.assertNotEqual(run('--resume', FIXTURE_PASSWORD='0').returncode, 0)
            self.assertEqual(steps.read_text().split(), ['create', 'password'])
            self.assertFalse(started.exists())
            self.assertTrue(account.exists(), retry.stderr)
            self.assertFalse(home.exists())
            self.assertEqual((journal / 'state').read_text().strip(), 'tools-ready')
            self.assertNotEqual(run('--resume').returncode, 0)
            reviewed = installer.read_text()
            installer.write_text(reviewed + '\n# changed fixture\n')
            self.assertNotEqual(run('--resume-standard-account', FIXTURE_AUTH='yes').returncode, 0)
            installer.write_text(reviewed)
            self.assertNotEqual(run('--resume-standard-account', FIXTURE_AUTH='yes', FIXTURE_VM='44444444-4444-4444-4444-444444444444').returncode, 0)
            self.assertNotEqual(run('--resume-standard-account', FIXTURE_AUTH='yes', FIXTURE_GROUPS='staff admin').returncode, 0)
            signals()
            self.assertNotEqual(run('--resume-standard-account').returncode, 0)
            self.assertEqual(signals(), ['working', 'password', 'refused'])
            self.assertFalse(agent.exists())
            self.assertTrue(home.is_dir())  # validated local account, but not yet authenticated
            self.assertEqual((journal / 'state').read_text().strip(), 'tools-ready')
            self.assertNotEqual(run(FIXTURE_CHOICE='2').returncode, 0)
            result = run(FIXTURE_CHOICE='1', FIXTURE_AUTH='yes', FIXTURE_BOOTSTRAP_FAIL='yes')
            self.assertNotEqual(result.returncode, 0, result.stderr)
            self.assertEqual((journal / 'state').read_text().strip(), 'account-ready')
            self.assertNotEqual(run('--resume', FIXTURE_ACCOUNT_GUID='55555555-5555-5555-5555-555555555555').returncode, 0)
            agent.write_text('tampered fixture agent')
            self.assertNotEqual(run('--resume').returncode, 0)
            agent.write_bytes((media / 'tart-guest-agent').read_bytes())
            receipt = agent.parent / 'qk-admin-rotation-v1'
            operations_before = log.read_text()
            compile_failed = run(FIXTURE_CHOICE='1', FIXTURE_ROTATION_COMPILE_FAIL='yes')
            self.assertNotEqual(compile_failed.returncode, 0, compile_failed.stderr)
            self.assertEqual((journal / 'state').read_text().strip(), 'account-ready')
            self.assertFalse(receipt.exists())
            operations_after = log.read_text()[len(operations_before):]
            self.assertIn('swiftc -sdk ', operations_after)
            self.assertNotIn('desktop-python -I -S ', operations_after)
            self.assertNotIn('\nrotate-admin ', operations_after)
            sdk = xcode / 'Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk'
            sdk.rmdir()
            missing_sdk = run(FIXTURE_CHOICE='1')
            self.assertNotEqual(missing_sdk.returncode, 0, missing_sdk.stderr)
            self.assertIn('reviewed Xcode macOS SDK is unavailable', missing_sdk.stderr)
            self.assertEqual((journal / 'state').read_text().strip(), 'account-ready')
            self.assertFalse(receipt.exists())
            sdk.mkdir()
            if desktop:
                # What can be tried again comes before the service, which installs once.
                generated = media / tart_bootstrap.ADMIN_PASSWORD
                generated.rename(root / 'aside')
                self.assertIn('administrator password is unavailable', run(FIXTURE_CHOICE='1').stderr)
                (root / 'aside').rename(generated)
                self.assertIn('automatic sign-in of qk-test', run(FIXTURE_CHOICE='1', FIXTURE_AUTOLOGIN_SET='no').stderr)
                self.assertNotIn('desktop-python -I -S ', log.read_text())
                self.assertEqual((journal / 'state').read_text().strip(), 'account-ready')
                denied = run(FIXTURE_CHOICE='1', FIXTURE_DESKTOP_FAIL='yes')
                self.assertNotEqual(denied.returncode, 0)
                self.assertEqual((journal / 'state').read_text().strip(), 'account-ready')
                self.assertFalse(receipt.exists())
            failed = run(FIXTURE_CHOICE='1', FIXTURE_ROTATION_FAIL='yes')
            self.assertNotEqual(failed.returncode, 0)
            self.assertEqual((journal / 'state').read_text().strip(), 'rotating-admin')
            self.assertFalse(receipt.exists())
            self.assertNotIn('shutdown -h now', log.read_text())
            self.assertNotEqual(run('--resume').returncode, 0)
            self.assertNotEqual(run(FIXTURE_CHOICE='1').returncode, 0)
            # Restore the synthetic pre-rotation checkpoint for a separate
            # success case. Production never resets this checkpoint.
            (journal / 'state').write_text('account-ready\n')
            failed = run(FIXTURE_CHOICE='1', FIXTURE_AUTOLOGIN_AFTER_ROTATION='yes')
            self.assertNotEqual(failed.returncode, 0)
            self.assertEqual((journal / 'state').read_text().strip(), 'rotating-admin')
            self.assertFalse(receipt.exists())
            self.assertNotIn('shutdown -h now', log.read_text())
            # Reset only the synthetic checkpoint for the next case.
            (journal / 'state').write_text('account-ready\n')
            result = run(FIXTURE_CHOICE='1')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(receipt.read_text().splitlines(), [
                'qk-admin-rotation-verified-v1', hashlib.sha256(installer.read_bytes()).hexdigest(),
                '11111111-1111-1111-1111-111111111111', 'f' * 64, tart_bootstrap.AUTO_LOGIN_MARKER])
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o444)
            self.assertTrue(home.is_dir())
            self.assertEqual(agent.read_bytes(), (media / 'tart-guest-agent').read_bytes())
            self.assertEqual((journal / 'state').read_text().strip(), 'completed')
            operations = log.read_text()
            self.assertEqual(operations.count('xip --expand'), 1)
            self.assertEqual(operations.count('xcodebuild -license'), 4)
            self.assertEqual(operations.count('xcodebuild -license accept'), 4)
            self.assertEqual(operations.count('xcodebuild -runFirstLaunch'), 3)
            self.assertEqual(operations.count('shutdown -h now'), 1)
            self.assertLess(operations.index('sysadminctl -autologin off'), operations.index('xip --expand'))
            self.assertLess(operations.rindex('sysadminctl -autologin status'), operations.index('shutdown -h now'))
            self.assertGreater(operations.rindex('sysadminctl -autologin status'), operations.rindex('rotate-admin '))
            self.assertIn('sudo -u qk-admin ', operations)
            self.assertEqual((root / 'auto-login-test').exists(), desktop)
            self.assertNotIn('abcd-efgh', operations + result.stdout + result.stderr)
            if desktop:
                self.assertIn('desktop-python -I -S ', operations)
                self.assertLess(operations.rindex('swiftc -sdk '), operations.rindex('desktop-python -I -S '))
                self.assertLess(operations.rindex('desktop-python -I -S '), operations.rindex('rotate-admin '))
            else:
                self.assertNotIn('desktop-python -I -S ', operations)

    def test_xcode_signature_requirement_is_valid_literal_and_rejects_synthetic_signer(self):
        if platform.system() != "Darwin":
            self.skipTest("codesign requires macOS")
        source = (first_boot.SOURCE.parent / "install-cli.sh").read_text()
        command = next(line.strip() for line in source.splitlines()
                       if line.strip().startswith("/usr/bin/codesign --verify --strict --deep -R "))
        args = shlex.split(command)
        requirement = args[args.index("-R") + 1]
        self.assertEqual(requirement, '=anchor apple and identifier "com.apple.dt.Xcode"')
        with tempfile.TemporaryDirectory() as temporary:
            fixture = Path(temporary) / "synthetic-code"
            fixture_source = Path(temporary) / "synthetic.swift"
            fixture_source.write_text("import Foundation\n")
            subprocess.run(["/usr/bin/swiftc", str(fixture_source), "-o", str(fixture)],
                           check=True, capture_output=True, timeout=host_isolation.stretched(120))
            subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--identifier",
                            "org.queuekeeper.signature-fixture", str(fixture)], check=True,
                           capture_output=True, timeout=host_isolation.stretched(30))
            command = args[:args.index("-R") + 1]
            environment = {**os.environ, "LC_ALL": "C"}
            allowed = subprocess.run([*command, '=identifier "org.queuekeeper.signature-fixture"', str(fixture)],
                                     capture_output=True, text=True, env=environment,
                                     timeout=host_isolation.stretched(30))
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            denied = subprocess.run([*command, requirement, str(fixture)],
                                    capture_output=True, text=True, env=environment,
                                    timeout=host_isolation.stretched(30))
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn("failed to satisfy specified code requirement", denied.stderr)
            self.assertNotIn("invalid requirement specification", denied.stderr)

    def test_native_rotation_uses_verified_directory_results_and_random_secret(self):
        if platform.system() != "Darwin":
            self.skipTest("OpenDirectory requires macOS")
        source = first_boot.SOURCE.with_name(tart_bootstrap.ROTATION_SOURCE)
        with tempfile.TemporaryDirectory() as temporary:
            executable = Path(temporary) / "synthetic-rotation"
            # Production code is type checked, never executed against the host.
            subprocess.run(["/usr/bin/swiftc", "-typecheck", str(source)], check=True,
                           timeout=host_isolation.stretched(120))
            subprocess.run(["/usr/bin/swiftc", "-D", "QK_TEST_ROTATION", str(source), "-o", str(executable)],
                           check=True, timeout=host_isolation.stretched(120))
            result = subprocess.run([str(executable)], check=True, capture_output=True,
                                    timeout=host_isolation.stretched(10))
            self.assertEqual(result.stdout, b"")
            self.assertEqual(result.stderr, b"")

    def test_copy_wire_uses_bounded_fragmented_transport_without_clipboard(self):
        if int(platform.mac_ver()[0].split(".")[0] or 0) < 27:
            self.skipTest("the guest copy wire requires macOS 27")
        sdk = subprocess.run(["/usr/bin/xcrun", "--sdk", "macosx", "--show-sdk-version"],
                             capture_output=True, text=True, timeout=host_isolation.stretched(30))
        if sdk.returncode or int(sdk.stdout.split(".")[0]) < 27:
            self.skipTest("the guest copy wire requires the macOS 27 SDK")
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "fixture.swift"
            binary = Path(temporary) / "fixture"
            source.write_text('''import Darwin
import Foundation
@main struct Fixture {
    @MainActor static func main() async throws {
        var pair: [Int32] = [-1, -1]
        precondition(socketpair(AF_UNIX, SOCK_STREAM, 0, &pair) == 0)
        defer { close(pair[0]); close(pair[1]) }
        let reader = SetupCopyWire(fd: pair[0]), writer = SetupCopyWire(fd: pair[1])
        try reader.prepare(); try writer.prepare()
        precondition(reader.awaitingRequestOnly())
        let nonce = SetupCopy.nonce(), request = SetupCopy.request(nonce, credential: "synthetic-credential")!
        let deadline = ProcessInfo.processInfo.systemUptime + 3
        let sender = Task { @MainActor in
            try await writer.send(Data(request.prefix(3)), deadline: deadline)
            try await Task.sleep(for: .milliseconds(40))
            try await writer.send(Data(request.dropFirst(3)), deadline: deadline)
        }
        let received = try await reader.receive(request.count, deadline: deadline)
        precondition(received == request)
        try await sender.value
        do {
            _ = try await reader.receive(1, deadline: ProcessInfo.processInfo.systemUptime + 0.05)
            preconditionFailure("expired read succeeded")
        } catch CopyWireError.expired {}
        let cancelled = Task { @MainActor in try await reader.receive(1, deadline: deadline) }
        cancelled.cancel()
        do { _ = try await cancelled.value; preconditionFailure("cancelled read succeeded") }
        catch is CancellationError {}
        do { _ = try await reader.receive(SetupCopy.maxBytes + SetupCopy.replySize + 1, deadline: deadline)
            preconditionFailure("oversized read succeeded")
        } catch CopyWireError.refused {}
        shutdown(pair[1], SHUT_RDWR)
        precondition(!reader.awaitingRequestOnly())
        do { _ = try await reader.receive(1, deadline: deadline); preconditionFailure("closed read succeeded") }
        catch CopyWireError.disconnected {}
    }
}
''')
            subprocess.run(["/usr/bin/swiftc", "-parse-as-library", "-target", "arm64-apple-macos27.0",
                            str(first_boot.COPY_WIRE), str(source), "-o", str(binary)], check=True,
                           capture_output=True, timeout=host_isolation.stretched(120))
            result = subprocess.run([str(binary)], capture_output=True, timeout=host_isolation.stretched(10))
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
            self.assertFalse(result.stdout)

    def test_optional_copy_companion_compiles_and_refuses_non_guest_invocation(self):
        if int(platform.mac_ver()[0].split(".")[0] or 0) < 27:
            self.skipTest("the guest copy companion requires macOS 27")
        sdk = subprocess.run(["/usr/bin/xcrun", "--sdk", "macosx", "--show-sdk-version"],
                             capture_output=True, text=True, timeout=host_isolation.stretched(30))
        if sdk.returncode or int(sdk.stdout.split(".")[0]) < 27:
            self.skipTest("the guest copy companion requires the macOS 27 SDK")
        with tempfile.TemporaryDirectory() as temporary:
            binary = Path(temporary) / tart_guest_copy.NAME
            approval = tart_guest_copy.build(binary)
            self.assertEqual(approval['sourceSha256'], tart_guest_copy.source_digest())
            self.assertEqual(approval['sha256'], hashlib.sha256(binary.read_bytes()).hexdigest())
            result = subprocess.run([str(binary), "fixture-refusal"], capture_output=True,
                                    timeout=host_isolation.stretched(10))
            self.assertIn(b"Refused", result.stderr)
            self.assertNotIn(b"Copy ready", result.stdout)

    def test_native_helper_compiles_refuses_missing_arguments_and_checks_controls(self):
        if int(platform.mac_ver()[0].split(".")[0] or 0) < 27:
            self.skipTest("native first boot requires macOS 27")
        sdk = subprocess.run(["/usr/bin/xcrun", "--sdk", "macosx", "--show-sdk-version"],
                             capture_output=True, text=True, timeout=host_isolation.stretched(30))
        if sdk.returncode or int(sdk.stdout.split(".")[0]) < 27:
            self.skipTest("native first boot requires the macOS 27 SDK")
        with tempfile.TemporaryDirectory() as temporary:
            helper = Path(temporary) / "first-boot"
            subprocess.run(["/usr/bin/swiftc", "-target", "arm64-apple-macos27.0", str(first_boot.SOURCE), str(first_boot.COPY_WIRE),
                            "-o", str(helper)], capture_output=True, check=True, timeout=host_isolation.stretched(120))
            result = subprocess.run([str(helper)], capture_output=True, timeout=host_isolation.stretched(10))
            self.assertEqual(result.returncode, 2)
            self.assertFalse(result.stdout)
            subprocess.run(["/usr/bin/swiftc", "-D", "QK_TEST_FIRST_BOOT_CONTROLS", "-target",
                            "arm64-apple-macos27.0", str(first_boot.SOURCE), str(first_boot.COPY_WIRE), "-o", str(helper)],
                           capture_output=True, check=True, timeout=host_isolation.stretched(120))
            result = subprocess.run([str(helper)], capture_output=True, timeout=host_isolation.stretched(10))
            self.assertEqual(result.returncode, 0)
            self.assertFalse(result.stdout)
            self.assertFalse(result.stderr)
