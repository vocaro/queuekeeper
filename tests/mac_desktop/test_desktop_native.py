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
let fence = FocusFence(target: 77)
fence.activated(77)
precondition(fence.intact)
fence.activated(78)
fence.activated(77)
precondition(!fence.intact)
let settings = [
    AXFact(role: "AXHeading", title: "Do Not Disturb", value: "", detail: ""),
    AXFact(role: "AXButton", title: "Allowed People", value: "None", detail: ""),
    AXFact(role: "AXButton", title: "Allowed Apps", value: "None", detail: ""),
    AXFact(role: "AXPopUpButton", title: "Allow Calls From", value: "No One", detail: ""),
    AXFact(role: "AXCheckBox", title: "Allow Repeated Calls", value: "0", detail: ""),
    AXFact(role: "AXCheckBox", title: "Time Sensitive Notifications", value: "0", detail: ""),
    AXFact(role: "AXCheckBox", title: "Intelligent Breakthrough & Silencing", value: "0", detail: "")
]
let active = AXFact(role: "AXMenuBarItem", title: "Focus", value: "Do Not Disturb", detail: "Focus: Do Not Disturb, On")
precondition(dndConfirmed(settings: settings, control: [active], needsIntelligent: true))
precondition(!dndConfirmed(settings: Array(settings.dropLast()), control: [active], needsIntelligent: true))
precondition(!dndConfirmed(settings: settings, control: [], needsIntelligent: false))
let wrong = AXFact(role: "AXButton", title: "Allowed Apps", value: "One app", detail: "")
precondition(!dndConfirmed(settings: settings + [wrong], control: [active], needsIntelligent: false))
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
precondition(visibleWindow([original, row(77, 11, CGRect(x: 800, y: 100, width: 100, height: 100))],
                           pid: 77, display: display) == nil)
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
print("confirmed synthetic evidence decisions")
''')
            executable = root / "native-fixture"
            subprocess.run(["/usr/bin/swiftc", "-D", "QK_RUNNER_TEST", str(main), str(tart_runner.CONSOLE_SOURCE),
                            "-o", str(executable)], check=True, timeout=host_isolation.stretched(120))
            ran = subprocess.run([str(executable)], check=True, capture_output=True,
                                 timeout=host_isolation.stretched(10))
            self.assertIn(b"confirmed synthetic evidence decisions", ran.stdout)
