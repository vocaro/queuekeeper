"""The runner reads only controlled observations and private synthetic files in these tests."""
import contextlib
import io
import hashlib
import json
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import host_isolation
from queuekeeper_mac_desktop import desktop_service, tart_runner as runner


class Runner(unittest.TestCase):
    def test_refusal_categories_sanitize_fixture_mounts_and_addresses(self):
        fixtures = {
            "mounts": "/dev/disk1 on /private/fixture (apfs, local, journaled)\n"
                      "private-share on /private/another (virtiofs, read-only)\n"
                      "opaque on /private/test (unrecognized-fs, local)\n",
            "addresses": "fixture0: flags=0\n    inet 127.0.0.1\n    inet 192.0.2.42\n"
                         "    inet6 fe80::1%fixture0\n    inet6 2001:db8::1\n",
        }
        def guest(*args):
            self.assertEqual(args[-2], runner.REFUSAL_DETAIL)
            with patch.object(sys, "argv", ["", args[-1]]), \
                 patch.object(subprocess, "check_output", return_value=fixtures[args[-1]]), \
                 contextlib.redirect_stdout(io.StringIO()) as output:
                exec(runner.REFUSAL_DETAIL, {})
            return output.getvalue()
        details = runner.refusal_details(guest, runner.GUEST_PYTHON,
                                         {"localMounts": "refused", "noRoutableAddresses": "refused"})
        self.assertEqual(details, {"mounts": {"apfs.local": 1, "virtiofs.local-not-reported": 1,
                                            "other.local": 1},
                                   "addresses": {"v4.loopback": 1, "v4.other": 1,
                                                 "v6.link-local": 1, "v6.other": 1}})
        self.assertEqual(runner.refusal_details(lambda *args: '{"private path":1}', runner.GUEST_PYTHON,
                                                {"localMounts": "unknown", "noRoutableAddresses": "confirmed"}), {})
        self.assertEqual(runner.refusal_details(lambda *args: self.fail("unnecessary diagnostic"),
                                                runner.GUEST_PYTHON,
                                                {"localMounts": "confirmed", "noRoutableAddresses": "confirmed"}), {})

    def test_keychain_refusal_categories_are_pinned_and_schema_limited(self):
        expected = runner.keychain_diagnostic_digest()
        facts = {"testLogin": "unavailable", "system": "private-key-present", "other": "not-listed"}
        def guest(*args, timeout):
            self.assertEqual(timeout, 165)
            self.assertEqual(args[-3], runner.KEYCHAIN_DETAIL)
            self.assertEqual(args[-2], runner.KEYCHAIN_DETAIL_SOURCE.read_text())
            return json.dumps(facts)
        self.assertEqual(runner.refusal_keychains(guest, runner.GUEST_PYTHON, "/Xcode.app", expected), (facts, None))
        self.assertEqual(runner.refusal_keychains(lambda *args: self.fail("changed diagnostic ran"),
                                                  runner.GUEST_PYTHON, "/Xcode.app", "f" * 64),
                         (None, "plan-mismatch"))
        for response, failure in (('{"system":"private identifier"}', "decode-failed"),
                                  ('{"failure":"compile-timeout"}', "compile-timeout"),
                                  ('{"failure":"private identifier"}', "decode-failed")):
            self.assertEqual(runner.refusal_keychains(lambda *args, **kwargs: response,
                                                      runner.GUEST_PYTHON, "/Xcode.app", expected),
                             (None, failure))
        def failed_transport(*args, **kwargs):
            raise ValueError("private fixture output")
        self.assertEqual(runner.refusal_keychains(failed_transport, runner.GUEST_PYTHON, "/Xcode.app", expected),
                         (None, "transport-failed"))
        with tempfile.TemporaryDirectory() as temporary:
            executable = Path(temporary) / "synthetic-keychain-categories"
            subprocess.run(["/usr/bin/swiftc", "-typecheck", str(runner.KEYCHAIN_DETAIL_SOURCE)],
                           check=True, timeout=host_isolation.stretched(120))
            subprocess.run(["/usr/bin/swiftc", "-D", "QK_TEST_KEYCHAIN", str(runner.KEYCHAIN_DETAIL_SOURCE),
                            "-o", str(executable)], check=True, timeout=host_isolation.stretched(120))
            # The test executable exercises only category combination and
            # path classification with synthetic strings, never Security APIs.
            result = subprocess.run([str(executable)], check=True, capture_output=True,
                                    timeout=host_isolation.stretched(10))
            self.assertEqual(result.stdout, b"")
            self.assertEqual(result.stderr, b"")

    def test_keychain_wrapper_compiles_under_exact_guest_environment_without_real_query(self):
        # Use the same reviewed source, but make its synthetic compile-time
        # branch unconditional. Never run the production Security observation.
        source = runner.KEYCHAIN_DETAIL_SOURCE.read_text().replace("#if QK_TEST_KEYCHAIN", "#if true")
        facts = {"testLogin": "unavailable", "system": "private-key-present", "other": "not-listed"}
        source += ( '\nprecondition(ProcessInfo.processInfo.environment["HOME"] == "/Users/qk-test")\n'
                   'precondition(ProcessInfo.processInfo.environment["SDKROOT"] == nil)\n'
                   'print(#"' + json.dumps(facts) + '"#)\n')
        developer = Path(subprocess.check_output(["/usr/bin/xcode-select", "-p"], text=True).strip())
        xcode = str(developer.parent.parent)
        result = subprocess.run([*runner.GUEST_PYTHON, "-c", runner.KEYCHAIN_DETAIL, source, xcode],
                                capture_output=True, text=True, timeout=host_isolation.stretched(165))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), facts)
        self.assertEqual(result.stderr, "")
        invalid = subprocess.run([*runner.GUEST_PYTHON, "-c", runner.KEYCHAIN_DETAIL,
                                  "synthetic invalid Swift", xcode], capture_output=True, text=True,
                                 timeout=host_isolation.stretched(165))
        self.assertEqual(json.loads(invalid.stdout), {"failure": "compile-failed"})
        self.assertEqual(invalid.stderr, "")

    def test_native_protocol_and_unknown_or_denied_observations(self):
        with tempfile.TemporaryDirectory(prefix="qk-runner-test-") as folder:
            root = Path(folder)
            main = root / "main.swift"
            main.write_text(runner.SOURCE.read_text() + '''
let local = "UniqueID: 502\\nNFSHomeDirectory: /Users/qk-test"
precondition(standardRecord(uid: 502, groups: ["staff"], local: local))
precondition(!standardRecord(uid: 502, groups: ["staff", "admin"], local: local))
precondition(!standardRecord(uid: 501, groups: ["staff"], local: local))
precondition(!standardRecord(uid: 502, groups: ["staff"], local: local + "\\nUnexpected: value"))
precondition(expectedTransportParent(nil) == nil)
precondition(expectedTransportParent("/Library/Application Support/Queuekeeper/tart-guest-agent") == true)
precondition(expectedTransportParent("/usr/local/bin/tart-guest-agent") == false)
let scoped = NativeFacts(testIdentity: true, visibleFileKeysEmpty: true, primaryConsole: "loginwindow",
                         localMounts: true, noRoutableAddresses: true)
var fresh = scoped
fresh.transportParent = true
fresh.visibleFileKeysEmpty = nil
let report = try fresh.freshReport()
precondition(report["mode"] as? String == "fresh-provisioning")
precondition(report["guestWideSigningKeys"] as? String == "unknown")
fresh.primaryConsole = "test-user-present"
do {
    _ = try fresh.freshReport()
    fatalError("desktop session accepted for a command-line profile")
} catch ProbeFailure.fresh {}
_ = try fresh.freshReport(desktop: true)
// macOS gives a desktop login private keys of its own; a command-line profile has none.
fresh.visibleFileKeysEmpty = false
_ = try fresh.freshReport(desktop: true)
fresh.primaryConsole = "loginwindow"
do {
    _ = try fresh.freshReport()
    fatalError("visible private key accepted for a command-line profile")
} catch ProbeFailure.fresh {}
fresh.visibleFileKeysEmpty = nil
// A login keychain that cannot be read never counts as empty.
precondition(signingIdentity() == "unknown")
fresh.primaryConsole = "user-present"
do {
    _ = try fresh.freshReport(desktop: true)
    fatalError("other user's session accepted")
} catch ProbeFailure.fresh {}
let desktop = desktopReadiness(identity: true, console: "test-user-present", sessionUID: getuid(),
                               onConsole: true, loginDone: true, displayAwake: true,
                               accessibility: true, capture: true)
precondition(desktop["desktopQualified"] as? Bool == false)
// launchd is another account's process, as sudo is to the guest's helper.
precondition(rootProcess(1))
precondition(!rootProcess(getpid()))
precondition(desktop["unlocked"] as? String == "unknown")
precondition(desktop["continuousGuard"] as? String == "unavailable")
let session = ["CGSSessionScreenIsLocked": false]
let console: [String: Any] = ["kCGSSessionOnConsoleKey": true, "kCGSSessionUserIDKey": getuid(),
                              "CGSSessionScreenIsLocked": false]
precondition(unlockedObservation(uid: getuid(), session: session, users: [console], consoleLocked: false) == true)
precondition(unlockedObservation(uid: getuid(), session: session, users: [console], consoleLocked: true) == false)
precondition(unlockedObservation(uid: getuid(), session: session, users: [console], consoleLocked: nil) == nil)
// A screen that was never locked has no flag of its own, only the console's.
let unmarked: [String: Any] = ["kCGSSessionOnConsoleKey": true, "kCGSSessionUserIDKey": getuid()]
precondition(unlockedObservation(uid: getuid(), session: [:], users: [unmarked], consoleLocked: false) == true)
precondition(unlockedObservation(uid: getuid(), session: [:], users: [unmarked], consoleLocked: true) == false)
precondition(unlockedObservation(uid: getuid(), session: [:], users: [unmarked], consoleLocked: nil) == nil)
precondition(unlockedObservation(uid: getuid(), session: ["CGSSessionScreenIsLocked": true], users: [unmarked], consoleLocked: false) == false)
precondition(unlockedObservation(uid: getuid(), session: ["CGSSessionScreenIsLocked": 0], users: [unmarked], consoleLocked: false) == nil)
precondition(unlockedObservation(uid: getuid(), session: session, users: [console], consoleLocked: 0) == nil)
precondition(unlockedObservation(uid: getuid(), session: session, users: [console, console], consoleLocked: false) == nil)

let wrong = desktopReadiness(identity: true, console: "test-user-present", sessionUID: nil,
                             onConsole: true, loginDone: true, displayAwake: nil,
                             accessibility: nil, capture: nil)
precondition(wrong["testConsole"] as? String == "refused")
fresh.primaryConsole = "loginwindow"
fresh.localMounts = nil
do {
    _ = try fresh.freshReport()
    fatalError("unknown local mounts qualified")
} catch ProbeFailure.fresh {}
let diagnostic = scoped.diagnostic()
precondition(diagnostic["visibleFileKeysEmpty"] as? String == "confirmed")
precondition(diagnostic["guestWideSigningKeys"] as? String == "unknown")
precondition(diagnostic["guestWidePersonalAccounts"] as? String == "unknown")
precondition(diagnostic["guestWidePrivacyGrants"] as? String == "unknown")
precondition(diagnostic["allConsoleSessions"] as? String == "unknown")
do {
    _ = try scoped.baseline().report()
    fatalError("scoped observations must not qualify guest-wide state")
} catch ProbeFailure.accounts {}
let clean = Observations(testIdentity: true, emptyAccounts: true, emptyKeychains: true,
                         emptyPrivacy: true, noConsole: true, localMounts: true, disconnectedAddresses: true)
let fields: [WritableKeyPath<Observations, Bool?>] = [
    \\.testIdentity, \\.emptyAccounts, \\.emptyKeychains, \\.emptyPrivacy,
    \\.noConsole, \\.localMounts, \\.disconnectedAddresses
]
for field in fields {
    for unavailable: Bool? in [false, nil] {
        var invalid = clean
        invalid[keyPath: field] = unavailable
        do {
            _ = try invalid.report()
            fatalError("accepted an unknown or denied observation")
        } catch is ProbeFailure {}
    }
}
let result = try JSONSerialization.data(withJSONObject: clean.report())
print(String(decoding: result, as: UTF8.self))
''')
            executable = root / "probe-fixture"
            subprocess.run(["/usr/bin/swiftc", "-D", "QK_RUNNER_TEST", str(main), "-o", str(executable)],
                           check=True, capture_output=True, timeout=host_isolation.stretched(120))
            result = subprocess.run([str(executable)], check=True, capture_output=True, timeout=host_isolation.stretched(10))
            self.assertEqual(json.loads(result.stdout), {
                "runnerVersion": runner.RUNNER_VERSION, "runnerProtocol": 1, "accountState": "pre-consent",
                "guiGrants": [], "gui": False, "network": "none", "personalAccounts": False,
                "reusableSigningKeys": False, "hostShares": False, "testIdentity": True,
            })

    def test_build_produces_pinned_standalone_executable(self):
        with tempfile.TemporaryDirectory(prefix="qk-runner-build-") as folder:
            output = Path(folder) / runner.RUNNER_VERSION
            digest = runner.build(output)
            desktop_service.check_hardened(output)
            self.assertEqual(digest, hashlib.sha256(output.read_bytes()).hexdigest())
            # Without both of these macOS denies Automation instead of asking the operator.
            signed = subprocess.run(["/usr/bin/codesign", "-d", "--entitlements", "-", "--xml", str(output)],
                                    check=True, capture_output=True, timeout=host_isolation.stretched(10))
            self.assertEqual(plistlib.loads(signed.stdout), runner.ENTITLEMENTS)
            self.assertIn(b"NSAppleEventsUsageDescription", output.read_bytes())
            # An unsupported operation exercises the shipped command without any guest observations.
            result = subprocess.run([str(output), "unsupported"], capture_output=True, timeout=host_isolation.stretched(10))
            self.assertEqual(result.returncode, 2)
            self.assertFalse(result.stdout)
            for command in ("desktop-v1", "desktop-work-v1"):
                result = subprocess.run([str(output), command], input=b"{}", capture_output=True,
                                        timeout=host_isolation.stretched(10))
                self.assertEqual(result.returncode, 2)
                self.assertFalse(result.stdout)
                self.assertIn(b"protected console service unavailable", result.stderr)
            with self.assertRaises(ValueError):
                runner.build(output)

    def test_staging_is_private_exclusive_and_idempotent(self):
        with tempfile.TemporaryDirectory(prefix="qk-runner-stage-") as folder:
            root = Path(folder)
            # The guest path is fixed in production. Substitute only the controlled test root.
            source = runner.STAGE.replace('"/Users/qk-test"', repr(str(root)))
            data = b"synthetic executable"
            digest = hashlib.sha256(data).hexdigest()
            def stage(data, digest, *earlier):
                return subprocess.run([sys.executable, "-I", "-c", source, digest, *earlier], input=data,
                                      capture_output=True, timeout=host_isolation.stretched(10))
            self.assertEqual(stage(data, digest).stdout, b"installed\n")
            output = root / ".qk-guest"
            self.assertEqual(output.read_bytes(), data)
            self.assertEqual(output.stat().st_mode & 0o777, 0o700)
            self.assertEqual(stage(data, digest).returncode, 0)
            self.assertEqual(stage(b"changed", hashlib.sha256(b"changed").hexdigest()).returncode, 2)
            self.assertEqual(output.read_bytes(), data)
            # Only the reviewed earlier runner is replaced.
            newer = hashlib.sha256(b"newer").hexdigest()
            self.assertEqual(stage(b"newer", newer, "0" * 64).returncode, 2)
            self.assertEqual(output.read_bytes(), data)
            for _ in range(2): self.assertEqual(stage(b"newer", newer, digest).stdout, b"installed\n")
            self.assertEqual((output.read_bytes(), output.stat().st_mode & 0o777), (b"newer", 0o700))
            self.assertEqual([path.name for path in root.iterdir()], [".qk-guest"])
            output.unlink()
            fixture = root / "unrelated"
            fixture.write_bytes(b"unrelated")
            output.symlink_to(fixture)
            self.assertEqual(stage(data, digest).returncode, 2)
            self.assertEqual(fixture.read_bytes(), b"unrelated")

    def test_dependency_and_refusal_output_is_fail_closed(self):
        system = "runner:\n /usr/lib/libSystem.B.dylib (compatibility version 1.0.0, current version 1.0.0)"
        self.assertTrue(runner.system_dependencies(system))
        self.assertFalse(runner.system_dependencies(system.replace("/usr/lib/", "@rpath/")))
        self.assertFalse(runner.system_dependencies("runner:"))
        self.assertNotIn("private fixture", runner.refusal(b"private fixture"))
        reason = "guest baseline: guest-wide personal accounts, data-protection keys and privacy grants cannot be verified through supported standard-login interfaces; inspect baseline-diagnostics"
        self.assertEqual(runner.refusal(reason.encode()), reason)


    def test_diagnostics_cannot_assert_guest_wide_absence_or_return_raw_data(self):
        observed = {"runnerVersion": runner.RUNNER_VERSION, "diagnosticProtocol": 1,
                    "testIdentity": "confirmed", "visibleFileKeysEmpty": "confirmed",
                    "primaryConsole": "loginwindow", "localMounts": "confirmed",
                    "noRoutableAddresses": "confirmed", "transportParent": "confirmed",
                    "guestWidePersonalAccounts": "unknown", "guestWideSigningKeys": "unknown",
                    "guestWidePrivacyGrants": "unknown", "allConsoleSessions": "unknown"}
        self.assertEqual(runner.diagnostic(json.dumps(observed)), observed)
        older = dict(observed, runnerVersion="qk-cli-3")
        self.assertEqual(runner.fresh_probe(json.dumps(dict(older, mode="fresh-provisioning")),
                                            version="qk-cli-3"), older)
        with self.assertRaises(ValueError):
            runner.fresh_probe(json.dumps(dict(older, mode="fresh-provisioning")))
        logged_in = dict(observed, primaryConsole="test-user-present")
        with self.assertRaises(ValueError):
            runner.fresh_probe(json.dumps(dict(logged_in, mode="fresh-provisioning")))
        self.assertEqual(runner.fresh_probe(json.dumps(dict(logged_in, mode="fresh-provisioning")),
                                            desktop=True), logged_in)
        with_keys = dict(observed, visibleFileKeysEmpty="refused")
        self.assertEqual(runner.fresh_probe(json.dumps(dict(with_keys, mode="fresh-provisioning")), desktop=True), with_keys)
        with self.assertRaises(ValueError):
            runner.fresh_probe(json.dumps(dict(with_keys, mode="fresh-provisioning")))

        scoped = dict(observed, mode="fresh-provisioning", visibleFileKeysEmpty="refused",
                      fileKeychains={"system": "private-key-present", "testLogin": "not-listed", "other": "not-listed"},
                      keychainDiagnosticSha256=runner.keychain_diagnostic_digest())
        self.assertEqual(runner.fresh_probe(json.dumps(scoped), system_keychain=True)["fileKeychains"],
                         scoped["fileKeychains"])
        for change in ({"system": "no-visible-private-key"}, {"testLogin": "private-key-present"},
                       {"other": "private-key-present"}, {"other": "unavailable"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                runner.fresh_probe(json.dumps(dict(scoped, fileKeychains=dict(scoped["fileKeychains"], **change))),
                                   system_keychain=True)
        for options in ({}, {"system_keychain": True, "desktop": True}):
            with self.assertRaises(ValueError):
                runner.fresh_probe(json.dumps(scoped), **options)
        with self.assertRaises(ValueError):
            runner.fresh_probe(json.dumps(dict(scoped, keychainDiagnosticSha256="0" * 64)), system_keychain=True)

        for change in ({"guestWideSigningKeys": "confirmed"}, {"primaryConsole": "private user"},
                       {"credentials": "private fixture"}, {"diagnosticProtocol": True}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "unavailable or incompatible"):
                runner.diagnostic(json.dumps(dict(observed, **change)))
