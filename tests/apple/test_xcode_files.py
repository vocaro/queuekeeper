"""What the Apple plugin tells the core about paths and programs inside an Xcode (vocaro/queuekeeper#686)."""
import unittest
from types import SimpleNamespace

import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper_apple import stale_packages, xcode_files


class XcodeFiles(unittest.TestCase):
    def test_a_helper_is_a_program_inside_an_xcode_other_than_xcodebuild(self):
        hub = "/Applications/Xcode.app/Contents/SharedFrameworks/DVTInstrumentsFoundation.framework/Resources/DTServiceHub"
        for command, expected in (
                (hub, "Xcode"),
                ("/Applications/Xcode.app/Contents/Developer/usr/bin/ibtoold --sending-client-environment", "Xcode"),
                ("/Applications/Xcode-beta.app/Contents/Developer/usr/bin/ibtoold", "Xcode"),
                ("/Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild test-without-building", None),
                ("/Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild", None),
                (f"/usr/bin/python3 {hub}", None),
                ("/Applications/MyXcode.app/Contents/MacOS/tool", None),
                ("/Applications/Xcode.app.old/Contents/MacOS/tool", None),
                ("", None)):
            with self.subTest(command=command):
                self.assertEqual(xcode_files.helper(command), expected)

    def test_an_xcode_in_applications_is_on_every_mac_and_one_elsewhere_is_not(self):
        for path in ("/Applications/Xcode.app", "/Applications/Xcode-beta.app/Contents/Developer"):
            self.assertTrue(xcode_files.shared(path), path)
        for path in ("/Applications/Xcode.app.old/x", "/Applications/MyXcode.app", "/tmp/Applications/Xcode.app"):
            self.assertFalse(xcode_files.shared(path), path)

    def test_a_resolved_version_an_info_plist_and_entitlements_make_release_lanes_due(self):
        for path in ("Package.resolved", "App.xcworkspace/xcshareddata/swiftpm/Package.resolved", "App/Info.plist",
                     "App/App.entitlements"):
            with self.subTest(path=path): self.assertTrue(xcode_files.release_due(path))
        for path in ("Package.swift", "project.yml", "App/InfoPlist.strings", "App/entitlements.md",
                     "App/OldPackage.resolved", "App/Package.resolved.txt", "Info.plist/readme"):
            with self.subTest(path=path): self.assertFalse(xcode_files.release_due(path))

    def test_registering_twice_adds_each_hook_once(self):
        hooks = SimpleNamespace(SHARED_PATHS=[], ADOPTED_HELPERS=[], SETUP_FORMULAE=[], CHECKOUT_MOVED=[],
                                RELEASE_DUE_AT_ONCE=[])
        xcode_files.register(hooks)
        xcode_files.register(hooks)
        self.assertEqual(vars(hooks), {"SHARED_PATHS": [xcode_files.shared], "ADOPTED_HELPERS": [xcode_files.helper],
                                       "SETUP_FORMULAE": ["xcodegen"], "CHECKOUT_MOVED": [stale_packages.forget],
                                       "RELEASE_DUE_AT_ONCE": [xcode_files.release_due]})


if __name__ == "__main__":
    unittest.main()
