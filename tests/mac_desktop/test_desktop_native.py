"""Compile production native evidence decisions against synthetic observations."""
from pathlib import Path
import subprocess
import tempfile
import unittest

import host_isolation
from queuekeeper_mac_desktop import tart_runner


class Native(unittest.TestCase):
    def test_real_guard_focus_window_and_frame_decisions(self):
        with tempfile.TemporaryDirectory(prefix="qk-native-console-") as directory:
            root = Path(directory)
            main = root / "main.swift"
            main.write_text(tart_runner.SOURCE.read_text() + '''
import CryptoKit
let fence = FocusFence(target: 77)
fence.activated(77)
precondition(fence.intact)
fence.activated(78)
fence.activated(77)
precondition(!fence.intact)
func row(_ pid: pid_t, _ number: CGWindowID, _ rect: CGRect) -> [String: Any] {
    [kCGWindowOwnerPID as String: pid, kCGWindowNumber as String: number,
     kCGWindowLayer as String: 0, kCGWindowAlpha as String: 1.0,
     kCGWindowBounds as String: rect.dictionaryRepresentation]
}
let display = CGRect(x: 0, y: 0, width: 1440, height: 900)
let bounds = CGRect(x: 100, y: 100, width: 500, height: 300)
let original = row(77, 9, bounds)
precondition(visibleWindow([original], pid: 77, display: display)?.number == 9)
precondition(visibleWindow([row(78, 10, bounds), original], pid: 77, display: display) == nil)
var prompt = row(78, 10, CGRect(x: 850, y: 100, width: 200, height: 100))
prompt[kCGWindowOwnerName as String] = "SecurityAgent"
precondition(visibleWindow([original, prompt], pid: 77, display: display) == nil)
prompt[kCGWindowLayer as String] = 23
prompt[kCGWindowOwnerName as String] = "Notification Center"
precondition(systemWindow([original, prompt]))
prompt[kCGWindowOwnerName as String] = "Mitteilungszentrale"
precondition(visibleWindow([prompt, original], pid: 77, display: display, program: { _ in "NotificationCenter" }) == nil)
precondition(visibleWindow([prompt, original], pid: 77, display: display, program: { _ in "Dock" })?.number == 9)
prompt[kCGWindowLayer as String] = -2147483601
precondition(!systemWindow([original, prompt], except: 77, program: { _ in "NotificationCenter" }))
precondition(visibleWindow([original, row(77, 11, CGRect(x: 800, y: 100, width: 100, height: 100))],
                           pid: 77, display: display) == nil)
precondition(consoleSession(["kCGSSessionIDKey": 257, "kCGSSessionAuditIDKey": 100002]) == "console-257")
precondition(consoleSession(["kCGSSessionAuditIDKey": 100002]) == "console-audit-100002")
precondition(consoleSession([:]) == nil)
var dock = row(79, 16, display)
dock[kCGWindowLayer as String] = 20
precondition(visibleWindow([dock, original], pid: 77, display: display, program: { _ in "Dock" })?.number == 9)
precondition(visibleWindow([dock, original], pid: 77, display: display, program: { _ in "Other" }) == nil)
dock[kCGWindowLayer as String] = 18
precondition(visibleWindow([dock, original], pid: 77, display: display, program: { _ in "Dock" }) == nil)
dock[kCGWindowLayer as String] = 20
dock[kCGWindowBounds as String] = CGRect(x: 0, y: 200, width: 1440, height: 700).dictionaryRepresentation
precondition(visibleWindow([dock, original], pid: 77, display: display, program: { _ in "Dock" }) == nil)
precondition(booksAccountIndicator(["Sign In…", "View My Account"]) == "sign-in-shown")
precondition(booksAccountIndicator(["Sign Out"]) == "sign-out-shown")
precondition(booksAccountIndicator(["Sign In", "Sign Out"]) == "unknown")
precondition(booksAccountIndicator([]) == "unknown")
let cursor = CGRect(x: 110, y: 120, width: 20, height: 15)
precondition(voiceRectangle(Data([0,120,0,110,0,135,0,130])) == cursor)
precondition(voiceRectangle(Data([0,135,0,110,0,120,0,130])) == nil)
let before = VoicePublication(pid: 42, start: 1, phrase: "old", cursor: cursor)
let spoken = VoicePublication(pid: 42, start: 1, phrase: "fresh", cursor: cursor)
precondition(freshVoicePublication(before: before, after: spoken, expected: "fresh", window: bounds,
                                  uninterrupted: true, navigated: true))
precondition(!freshVoicePublication(before: spoken, after: spoken, expected: "fresh", window: bounds,
                                   uninterrupted: true, navigated: true))
precondition(!freshVoicePublication(before: before, after: spoken, expected: "fresh", window: bounds,
                                   uninterrupted: true, navigated: false))
precondition(!freshVoicePublication(before: before, after: spoken, expected: "fresh", window: bounds,
                                   uninterrupted: false, navigated: true))
let frames = FrameCollector()
let tile = Data((0..<768).map { UInt8($0 % 256) })
frames.record(FrameFact(time: 1, rgb: tile))
frames.record(FrameFact(time: 1, rgb: tile))
precondition(frames.advancing() == nil)
frames.record(FrameFact(time: 2, rgb: tile))
precondition(frames.advancing()?.time == 2)
let blank = FrameCollector()
blank.record(FrameFact(time: 1, rgb: Data(repeating: 0, count: 768)))
blank.record(FrameFact(time: 2, rgb: Data(repeating: 0, count: 768)))
precondition(blank.advancing() == nil)
var syntheticClock: UInt64 = 10
let continuous = FrameCollector(clock: { syntheticClock })
let continuedFence = FocusFence(target: 77)
continuous.record(FrameFact(time: 1, rgb: tile))
continuous.record(FrameFact(time: 2, rgb: tile))
continuous.armContinuous(maximumAge: 5, onLoss: { continuedFence.interrupt() })
precondition(continuous.advancing(after: 2) == nil)
syntheticClock = 12
continuous.record(FrameFact(time: 3, rgb: tile))
precondition(continuous.advancing(after: 2, within: 5)?.time == 3)
syntheticClock = 18
precondition(continuous.advancing(within: 5) == nil)
continuous.record(FrameFact(time: 4, rgb: tile))
precondition(!continuedFence.intact && continuous.advancing() == nil)
let blankDuringWork = FrameCollector(clock: { syntheticClock })
let blankFence = FocusFence(target: 77)
blankDuringWork.record(FrameFact(time: 1, rgb: tile))
blankDuringWork.record(FrameFact(time: 2, rgb: tile))
blankDuringWork.armContinuous(maximumAge: 5, onLoss: { blankFence.interrupt() })
blankDuringWork.record(FrameFact(time: 3, rgb: Data(repeating: 0, count: 768)))
blankDuringWork.record(FrameFact(time: 4, rgb: tile))
precondition(!blankFence.intact && blankDuringWork.advancing() == nil)
let fixtureData = Data("private synthetic fixture".utf8)
let name = "12345678-1234-1234-1234-123456789abc"
let digest = SHA256.hash(data: fixtureData).map { String(format: "%02x", $0) }.joined()
let fixture = try ScratchFixture(["id": name, "name": name + ".epub", "sha256": digest])
let store = ScratchStore(home: CommandLine.arguments[1], uid: getuid())
let lease = String(repeating: "a", count: 32)
let staged = try store.stage(fixture, data: fixtureData, lease: lease)
let raw = try JSONSerialization.data(withJSONObject: staged)
let roundtrip = try JSONSerialization.jsonObject(with: raw) as! [String: Any]
let identity = roundtrip["fileIdentity"] as! [String: Any]
func rejectsScratch(_ work: () throws -> Void) {
    do { try work(); fatalError("unsafe scratch operation accepted") }
    catch is ConsoleRefusal {} catch { fatalError("unexpected scratch error") }
}
rejectsScratch { _ = try store.stage(fixture, data: fixtureData, lease: lease) }
rejectsScratch { _ = try store.remove(fixture, lease: lease, identity: ["device": 0, "inode": 1]) }
let scratchFile = URL(fileURLWithPath: CommandLine.arguments[1]).appendingPathComponent(".qk-desktop/" + lease + "/scratch/" + fixture.name)
let alias = scratchFile.deletingLastPathComponent().appendingPathComponent("alias")
try FileManager.default.linkItem(at: scratchFile, to: alias)
rejectsScratch { _ = try store.remove(fixture, lease: lease, identity: identity) }
try FileManager.default.removeItem(at: alias)
let removed = try store.remove(fixture, lease: lease, identity: identity)
precondition(removed)
let alreadyRemoved = try store.remove(fixture, lease: lease, identity: identity)
precondition(alreadyRemoved)
print("confirmed synthetic evidence decisions")
''')
            executable = root / "native-fixture"
            subprocess.run(["/usr/bin/swiftc", "-D", "QK_RUNNER_TEST", str(main), str(tart_runner.CONSOLE_SOURCE),
                            "-o", str(executable)], check=True, timeout=host_isolation.stretched(120))
            ran = subprocess.run([str(executable), str(root)], check=True, capture_output=True,
                                 timeout=host_isolation.stretched(10))
            self.assertIn(b"confirmed synthetic evidence decisions", ran.stdout)
