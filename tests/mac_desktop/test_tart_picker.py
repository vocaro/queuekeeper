"""Build the real picker fixture and exercise its file and result checks without GUI operations."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

import host_isolation
from queuekeeper_mac_desktop import guest_desktop, tart_picker, tart_runner


class Picker(unittest.TestCase):
    def test_build_binds_every_signed_bundle_file(self):
        with tempfile.TemporaryDirectory(prefix="qk-picker-build-") as directory:
            app = Path(directory) / tart_picker.APP_NAME
            manifest = tart_picker.build(app)
            self.assertEqual(manifest, tart_picker.manifest(app))
            self.assertEqual(manifest["bundle"], tart_picker.BUNDLE)
            self.assertEqual(manifest["files"]["Contents/MacOS/qk-picker"],
                             hashlib.sha256((app / "Contents/MacOS/qk-picker").read_bytes()).hexdigest())
            with self.assertRaises(FileExistsError):
                tart_picker.build(app)
            approved = {"path": str(app), "manifest": manifest}
            payload = tart_picker.payload(approved)
            home = Path(directory) / "synthetic-home"
            home.mkdir(mode=0o700)
            stage = tart_picker.STAGE.replace('"/Users/qk-test"', repr(str(home)))
            verify = tart_picker.VERIFY.replace('"/Users/qk-test"', repr(str(home)))
            guest_app = home / ".qk-picker" / tart_picker.APP_NAME
            for _ in range(2):
                result = subprocess.run([sys.executable, "-I", "-c", stage], input=payload, capture_output=True,
                                        check=True, timeout=host_isolation.stretched(20))
                self.assertEqual(result.stdout, b"installed\n")
            result = subprocess.run([sys.executable, "-I", "-c", verify, json.dumps(manifest)],
                                    capture_output=True, check=True, timeout=host_isolation.stretched(10))
            self.assertEqual(result.stdout, b"verified\n")
            subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(guest_app)],
                           check=True, timeout=host_isolation.stretched(30))
            (guest_app / "Contents/Info.plist").write_bytes(b"changed")
            for script, arguments, stdin in ((stage, [], payload), (verify, [json.dumps(manifest)], None)):
                refused = subprocess.run([sys.executable, "-I", "-c", script, *arguments], input=stdin,
                                         capture_output=True, timeout=host_isolation.stretched(10))
                self.assertEqual(refused.returncode, 2)
                self.assertFalse(refused.stdout)
            (app / "alias").symlink_to(app / "Contents/Info.plist")
            with self.assertRaises(OSError):
                tart_picker.manifest(app)

    def test_in_process_results_require_cancel_and_exact_private_fixture(self):
        with tempfile.TemporaryDirectory(prefix="qk-picker-test-") as directory:
            root = Path(directory)
            scratch = root / "scratch"
            scratch.mkdir(mode=0o700)
            identifier = str(uuid.uuid4())
            contents = guest_desktop.fixture(identifier)
            fixture = scratch / (identifier + ".epub")
            fixture.write_bytes(contents)
            fixture.chmod(0o600)
            book = {"id": identifier, "name": fixture.name, "sha256": hashlib.sha256(contents).hexdigest()}
            args = {"attempt": "1" * 32, "lease": "2" * 32, "challenge": "3" * 32, "fixture": book}
            request = root / "request.json"
            request.write_text(json.dumps(args))
            main = root / "main.swift"
            main.write_text(tart_runner.SOURCE.read_text() + '''
import Foundation
import Darwin
let request = try PickerRequest.parse(Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1])))
precondition(request.valid)
let scratch = URL(fileURLWithPath: CommandLine.arguments[2], isDirectory: true)
let file = VerifiedPickerFile(book: request.fixture, directory: scratch, uid: getuid())
try file.verify()
func rejects(_ operation: () throws -> Void) {
    do { try operation(); fatalError("unsafe picker observation accepted") }
    catch is PickerError {} catch { fatalError("unexpected picker error") }
}
func command(_ operation: String, _ challenge: String, _ fixture: PickerBook?) -> PickerCommand {
    PickerCommand(attempt: request.attempt, lease: request.lease,
                  challenge: String(repeating: challenge, count: 32), operation: operation, fixture: fixture)
}
var session = PickerSession()
rejects { try session.accept(command("stage", "1", request.fixture)) }
try session.accept(command("ready", "1", nil))
rejects { try session.accept(command("stage", "1", request.fixture)) }
try session.accept(command("stage", "2", request.fixture))
rejects { try session.accept(command("select", "3", request.fixture)) }
rejects { try session.accept(command("open-documents", "3", nil)) }
try session.accept(command("open-documents", "3", request.fixture))
try session.accept(command("cancel", "4", request.fixture))
try session.accept(command("open-scratch", "5", request.fixture))
try session.accept(command("select", "6", request.fixture))
try session.accept(command("restore", "7", request.fixture))
precondition(session.phase == "restore")
var observations = PickerObservations()
rejects { try observations.scratchCompleted(selection: file.url, file: file, directoryUnchanged: true) }
rejects { try observations.documentsCompleted(canceled: false, selection: file.url, directoryUnchanged: true) }
rejects { try observations.documentsCompleted(canceled: true, selection: nil, directoryUnchanged: false) }
try observations.documentsCompleted(canceled: true, selection: nil, directoryUnchanged: true)
precondition(observations.imported.isEmpty)
let other = scratch.appendingPathComponent("other.epub")
rejects { try observations.scratchCompleted(selection: other, file: file, directoryUnchanged: true) }
try Data("extra".utf8).write(to: other)
rejects { try file.verify() }
try FileManager.default.removeItem(at: other)
rejects { try observations.scratchCompleted(selection: file.url, file: file, directoryUnchanged: false) }
try observations.scratchCompleted(selection: file.url, file: file, directoryUnchanged: true)
precondition(observations.imported == [request.fixture])
rejects { try observations.scratchCompleted(selection: file.url, file: file, directoryUnchanged: true) }
try Data("changed".utf8).write(to: file.url)
rejects { try file.verify() }
try FileManager.default.removeItem(at: file.url)
try FileManager.default.createSymbolicLink(at: file.url, withDestinationURL: URL(fileURLWithPath: CommandLine.arguments[1]))
rejects { try file.verify() }
print("done")
''')
            executable = root / "picker-test"
            subprocess.run(["/usr/bin/swiftc", "-D", "QK_RUNNER_TEST", "-D", "QK_PICKER_TEST",
                            str(tart_picker.SOURCE), str(main), "-o", str(executable)],
                           check=True, timeout=host_isolation.stretched(120))
            result = subprocess.run([str(executable), str(request), str(scratch)],
                                    check=True, capture_output=True, timeout=host_isolation.stretched(10))
            self.assertEqual(result.stdout, b"done\n")
