"""The Swift tests of a project and what a lane's command selects of them (#289)."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401 -- first, as every test module
from queuekeeper import config, lane_coverage, plugins
from queuekeeper.lane_coverage import COULD_NOT_TELL, EVERY_TEST_HAS_A_LANE, TESTS_WITHOUT_A_LANE
from queuekeeper_apple import lane_tests

MANIFEST = 'let package = Package(name: "P", targets: [.testTarget(name: "PTests")])\n'
XCTEST = "import XCTest\nfinal class {name}: XCTestCase {{\n    func testIt() {{ }}\n}}\n"
SWIFT_TESTING = '@testable import P\nimport Testing\n\n@Suite("words")\nstruct {name} {{\n    @Test func it() {{ }}\n}}\n'


def lane(*command):
    return {"command": list(command)}


class Project(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.enterContext(patch.object(plugins, "TEST_READERS", [lane_tests.READER]))
        self.files = []

    def write(self, path, text=""):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        self.files.append(path)

    def package(self):
        self.write("Package.swift", MANIFEST)
        self.write("Tests/PTests/Covered.swift", XCTEST.format(name="Covered"))

    def report(self, lanes, **settings):
        return lane_coverage.report(self.root, {"lanes": lanes, "testLanes": settings}, tracked=self.files)


class Reading(Project):
    def selected(self, *command):
        return self.report({"lane": lane(*command)})

    def test_swift_test_reads_the_named_package_and_a_target_path(self):
        self.write("Sub/Package.swift", '.testTarget(name: "S", path: "Checks/S")')
        self.write("Sub/Checks/S/A.swift", XCTEST.format(name="A"))
        self.write("Tests/PTests/Other.swift", XCTEST.format(name="Other"))
        result = self.selected("swift", "test", "--package-path", "Sub")
        self.assertEqual((result["withLane"], result["noLane"]), (1, ["Tests/PTests/Other.swift: Other"]))

    def test_eng_xctest_reads_as_swift_test_does(self):
        self.package()
        self.assertEqual(self.selected("python3", "scripts/qk", "apple", "xctest", "--jobs", "6")["result"], EVERY_TEST_HAS_A_LANE)

    def test_unadmitted_changes_nothing_of_what_a_runner_selects(self):
        self.package()
        self.write("Tests/PTests/Other.swift", XCTEST.format(name="Other"))
        runners = {("apple", "xctest"), ("apple", "simulator-tests")}
        for words in (["xctest", "--unadmitted", "--filter", "Covered"],
                      ["simulator-tests", "--unadmitted", "-only-testing:PTests/Covered"]):
            with self.subTest(words), patch.object(plugins, "RUNNERS", runners):
                result = self.selected("qk", "apple", *words)
                self.assertEqual((result["unreadLanes"], result["noLane"]), ({}, ["Tests/PTests/Other.swift: Other"]))

    def test_a_filter_selects_the_classes_it_matches_and_skip_removes_them(self):
        self.package()
        self.write("Tests/PTests/Other.swift", XCTEST.format(name="Other"))
        result = self.selected("env", "A=1", "swift", "test", "--filter", "PTests.Covered")
        self.assertEqual(result["noLane"], ["Tests/PTests/Other.swift: Other"])
        result = self.selected("swift", "test", "--skip", "Other$")
        self.assertEqual(result["noLane"], ["Tests/PTests/Other.swift: Other"])

    def test_a_filter_that_may_name_single_tests_cannot_be_read(self):
        self.package()
        for pattern in ["Covered/testIt", "testIt"]:  # one spells a test, and the other matches no class
            with self.subTest(pattern):
                self.assertEqual(self.selected("swift", "test", "--filter", pattern)["result"], COULD_NOT_TELL)

    def test_a_manifest_that_computes_its_targets_cannot_be_read(self):
        self.write("Package.swift", "let package = Package(name: \"P\", targets: names.map(Target.testTarget))\n")
        self.write("Tests/PTests/A.swift", XCTEST.format(name="A"))
        self.assertEqual(self.selected("swift", "test")["result"], COULD_NOT_TELL)

    def test_a_missing_manifest_cannot_be_read(self):
        self.write("Tests/PTests/A.swift", XCTEST.format(name="A"))
        self.assertIn("Package.swift", self.selected("swift", "test")["unreadLanes"]["lane"])

    def test_a_scheme_or_a_whole_target_cannot_be_read_but_a_named_class_can(self):
        self.write("App/AUITests/Flow.swift", XCTEST.format(name="Flow"))
        self.assertEqual(self.selected("xcodebuild", "test", "-scheme", "App")["result"], COULD_NOT_TELL)
        self.assertEqual(self.selected("xcodebuild", "test", "-only-testing:AUITests")["result"], COULD_NOT_TELL)
        self.assertEqual(self.selected("xcodebuild", "test", "-skip-testing:AUITests/Flow")["result"], COULD_NOT_TELL)
        self.assertEqual(self.selected("xcodebuild", "test", "-only-testing:AUITests/Flow/testIt")["result"],
                         EVERY_TEST_HAS_A_LANE)
        self.assertEqual(self.selected("xcodebuild", "test", "-only-testing:AUITests/Elsewhere")["result"],
                         TESTS_WITHOUT_A_LANE)

    def test_eng_simulator_tests_reads_its_named_classes_as_xcodebuild_does(self):
        self.write("App/AUITests/Flow.swift", XCTEST.format(name="Flow"))
        run = ("python3", "scripts/qk", "apple", "simulator-tests", "--scheme", "P", "--device", "iPhone-17-Pro", "--")
        self.assertEqual(self.selected(*run, "-only-testing:AUITests/Flow")["result"], EVERY_TEST_HAS_A_LANE)
        self.assertEqual(self.selected(*run, "-only-testing:AUITests/Elsewhere")["result"], TESTS_WITHOUT_A_LANE)
        # A device type's own selection adds or narrows, and is not read as every device's (vocaro/queuekeeper#663).
        own = self.selected(*run[:-1], "--device-test-arg", "iPhone-17-Pro=-skip-testing:AUITests/Flow", "--",
                            "-only-testing:AUITests/Flow")
        self.assertEqual(own["result"], COULD_NOT_TELL)
        self.assertIn("--device-test-arg", own["unreadLanes"]["lane"])
        # Negative controls: what a scheme holds, a whole target and a skip are not spelled out class by class.
        for words in ((), ("-only-testing:AUITests",), ("-skip-testing:AUITests/Flow",)):
            with self.subTest(words):
                self.assertEqual(self.selected(*run, *words)["result"], COULD_NOT_TELL)

    def test_commands_that_run_no_test_select_none_and_are_read(self):
        self.write("App/AUITests/Flow.swift", XCTEST.format(name="Flow"))
        for command in (["xcodebuild", "build", "-scheme", "A"], ["swift", "build"], ["swift", "run", "Tool"]):
            with self.subTest(command):
                self.assertEqual(self.selected(*command)["result"], TESTS_WITHOUT_A_LANE)

    def test_a_record_that_holds_a_test_is_counted_and_one_that_holds_none_is_not(self):
        self.package()
        self.write("evidence/T.swift", XCTEST.format(name="Frozen"))
        self.write("evidence/P.swift", "struct P { }\n")
        result = self.selected("swift", "test")
        self.assertEqual((result["result"], result["skipped"]), (EVERY_TEST_HAS_A_LANE, 1))


class Finding(Project):
    def found(self, **files):
        for name, text in files.items(): self.write(f"{name}.swift", text)
        result = self.report({"none": lane("swift", "build")})
        return sorted(line.split(": ")[1] for line in result["noLane"])

    def test_xctest_classes_and_swift_testing_suites(self):
        self.assertEqual(self.found(A=XCTEST.format(name="A"), B=SWIFT_TESTING.format(name="B")), ["A", "B"])

    def test_a_class_deriving_from_another_files_test_case_is_found_and_a_bare_base_is_not(self):
        self.assertEqual(self.found(
            Base="import XCTest\nclass Base: XCTestCase { func helper() { } }\n",
            Derived="import XCTest\nfinal class Derived: Base { func testIt() { } }\n"), ["Derived"])

    def test_a_test_in_a_struct_without_suite_is_its_structs_and_a_free_test_its_files(self):
        self.assertEqual(self.found(
            InStruct="import Testing\nstruct Plain {\n    @Test func a() { }\n}\n",
            Free="import Testing\n@Test func b() { }\n"), ["Free", "Plain"])

    def test_a_test_in_a_comment_or_a_string_is_no_test(self):
        self.assertEqual(self.found(
            Quiet='import XCTest\n// final class Hidden: XCTestCase { func testA() { } }\n'
                  'let text = """\nfinal class Quoted: XCTestCase { func testB() { } }\n"""\n'
                  'let line = "class Inline: XCTestCase { func testC() { } }"\n'), [])

    def test_a_class_method_declares_no_class(self):
        self.assertEqual(self.found(
            Holder="import XCTest\nfinal class Holder: XCTestCase {\n    class func make() { }\n    func testIt() { }\n}\n"),
            ["Holder"])

    def test_at_test_without_the_testing_import_is_no_test(self):
        self.assertEqual(self.found(Macro="@Test func notSwiftTesting() { }\n"), [])


class ThisRepository(unittest.TestCase):
    def test_the_toolkits_swift_tests_each_have_a_lane(self):
        root = config.TOOLKIT_ROOT
        with patch.object(plugins, "TEST_READERS", [lane_tests.READER]):
            whole = lane_coverage.report(root, config.load(root))
        self.assertEqual(whole["unreadLanes"], {})
        for suite in ("AppKitSnapshotTests", "GoldenTests", "OffscreenWindowTests", "SRGBPixelSamplerTests",
                      "VoiceOverSpeechTests", "UIKitSnapshotTests", "SpeechFixtureTests"):
            with self.subTest(suite):
                self.assertFalse([line for line in whole["noLane"] if line.endswith(f": {suite}")], "belongs to a gate lane")


if __name__ == "__main__":
    unittest.main()
