"""lane_coverage: every test has a lane, some test has none, and could not tell are three answers (#289)."""
import contextlib
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
import host_isolation  # noqa: F401 -- isolates this module's host state as every test module's
from queuekeeper import cli, config, lane_coverage, parallel, plugins
from queuekeeper.lane_coverage import COULD_NOT_TELL, EVERY_TEST_HAS_A_LANE, NO_TESTS_FOUND, TESTS_WITHOUT_A_LANE

PYTHON = "import unittest\n\n\nclass {name}(unittest.TestCase):\n    def test_it(self): pass\n"
SCRIPT = ["bash", "scripts/ci.sh"]
SUITE = ["qk", "unittest", "-s", "tests"]


def lane(*command):
    return {"command": list(command)}


class Project(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.files = []

    def write(self, path, text=""):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        self.files.append(path)

    def package(self):
        self.write("tests/test_covered.py", PYTHON.format(name="Covered"))

    def report(self, lanes, **settings):
        return lane_coverage.report(self.root, {"lanes": lanes, "testLanes": settings}, tracked=self.files)


class Answers(Project):
    def test_a_test_a_lane_selects_is_every_test_has_a_lane(self):
        self.package()
        result = self.report({"tests": lane(*SUITE, "--jobs", "4")})
        self.assertEqual((result["result"], result["tests"], result["withLane"]), (EVERY_TEST_HAS_A_LANE, 1, 1))
        self.assertEqual(lane_coverage.doctor_warnings(result), [])

    def test_a_test_no_lane_selects_is_named_once_every_lane_was_read(self):
        self.package()
        self.write("Examples/Host/UITests/test_stale.py", PYTHON.format(name="Stale"))
        result = self.report({"tests": lane(*SUITE), "docs": lane("python3", "scripts/qk", "docs", "check")})
        self.assertEqual(result["result"], TESTS_WITHOUT_A_LANE)
        self.assertEqual(result["noLane"], ["Examples/Host/UITests/test_stale.py: Examples.Host.UITests.test_stale"])
        self.assertEqual(result["undetermined"], {})
        warning, = lane_coverage.doctor_warnings(result)
        self.assertIn("1 test(s) belong to no lane", warning)
        self.assertIn("test_stale", warning)

    def test_an_unread_lane_makes_an_unselected_test_could_not_tell_and_never_a_pass_or_a_finding(self):
        self.package()
        self.write("Examples/Host/UITests/test_stale.py", PYTHON.format(name="Stale"))
        result = self.report({"tests": lane(*SUITE), "ui": lane(*SCRIPT)})
        self.assertEqual(result["result"], COULD_NOT_TELL)
        self.assertEqual(result["noLane"], [])  # it may be in the unread lane, so it is not reported as having none
        self.assertEqual(result["undetermined"], {"Examples/Host/UITests": 1})
        self.assertIn("bash scripts/ci.sh", result["unreadLanes"]["ui"])
        warning, = lane_coverage.doctor_warnings(result)
        self.assertIn("could not tell", warning)
        self.assertIn("not a pass", warning)

    def test_an_unread_lane_does_not_matter_once_a_read_lane_selects_every_test(self):
        """could-not-tell's negative control: the unread lane can add nothing to a test already known to have a lane."""
        self.package()
        result = self.report({"tests": lane(*SUITE), "ui": lane(*SCRIPT)})
        self.assertEqual(result["result"], EVERY_TEST_HAS_A_LANE)
        self.assertIn("ui", result["unreadLanes"])

    def test_a_test_file_that_cannot_be_read_is_could_not_tell_though_every_other_test_has_a_lane(self):
        self.package()
        self.files.append("tests/test_gone.py")
        result = self.report({"tests": lane(*SUITE)})
        self.assertEqual(result["result"], COULD_NOT_TELL)
        self.assertIn("tests/test_gone.py", result["problems"][0])
        self.assertIn("not a pass", lane_coverage.doctor_warnings(result)[0])

    def test_a_project_git_fails_to_list_is_could_not_tell(self):
        self.package()
        failed = subprocess.CompletedProcess([], 128, b"", b"fatal: index file corrupt")
        with patch.object(lane_coverage.subprocess, "run", return_value=failed):
            result = lane_coverage.report(self.root, {"lanes": {"tests": lane(*SUITE)}})
        self.assertEqual(result["result"], COULD_NOT_TELL)
        self.assertIn("could not be listed", result["problems"][0])
        self.assertIn("not a pass", lane_coverage.doctor_warnings(result)[0])

    def test_a_directory_that_is_no_repository_tracks_no_test(self):
        """The negative control of the last: no failure of git, and no pass either."""
        self.package()
        result = lane_coverage.report(self.root, {"lanes": {"tests": lane(*SUITE)}})
        self.assertEqual((result["result"], result["problems"]), (NO_TESTS_FOUND, []))

    def test_a_test_not_in_git_yet_is_read_and_an_ignored_one_is_not(self):
        """A test just written is not passed over before its first `git add` (vocaro/queuekeeper#737)."""
        self.package()
        self.write(".gitignore", "build/\n")
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        for path in ("tools/test_new.py", "tools/build/test_ignored.py"): self.write(path, PYTHON.format(name="New"))
        lanes = {"tests": lane(*SUITE), "tools": {**lane("qk", "unittest", "-s", "tools"), "here": "a device"}}
        result = lane_coverage.report(self.root, {"lanes": {"tests": lanes["tests"]}})
        self.assertEqual((result["result"], result["tests"], result["noLane"]),
                         (TESTS_WITHOUT_A_LANE, 2, ["tools/test_new.py: tools.test_new"]))
        # A run of the new test by hand is placed as the lane that selects it asks.
        placed = lane_coverage.placement(self.root, {"lanes": lanes}, ["unittest", "-s", "tools"])
        self.assertEqual(placed.here if placed else None, {"tools": "a device"})
        # What a batch would skip is a question of the files Git tracks.
        self.assertNotIn("tools/test_new.py", lane_coverage.tracked_files(self.root))

    def test_finding_no_test_is_no_pass_and_no_warning(self):
        self.write("src/p.py", "P = 1\n")
        result = self.report({"build": lane("qk", "docs", "check")})
        self.assertEqual(result["result"], NO_TESTS_FOUND)
        self.assertEqual(lane_coverage.doctor_warnings(result), [])


class Excluded(Project):
    def test_a_skipped_path_is_out_and_counted(self):
        self.package()
        self.write("Examples/Kept/test_record.py", PYTHON.format(name="Record"))
        result = self.report({"tests": lane(*SUITE)}, skip={"Examples/Kept/": "a qualification kept as a record"})
        self.assertEqual((result["result"], result["tests"], result["skipped"]), (EVERY_TEST_HAS_A_LANE, 1, 1))

    def test_a_skip_key_without_a_slash_is_one_file(self):
        self.package()
        self.write("Examples/Kept/test_record.py", PYTHON.format(name="Record"))
        self.write("Examples/Kept/test_other.py", PYTHON.format(name="Other"))
        result = self.report({"tests": lane(*SUITE)}, skip={"Examples/Kept/test_record.py": "a record"})
        self.assertEqual(result["noLane"], ["Examples/Kept/test_other.py: Examples.Kept.test_other"])

    def test_measurements_evidence_and_vendored_code_stay_out_without_being_named(self):
        self.package()
        for path in ["measurements/a/test_t.py", "evidence/b/test_t.py", "Sources/ThirdParty/x/test_t.py"]:
            self.write(path, PYTHON.format(name="Frozen"))
        result = self.report({"tests": lane(*SUITE)})
        self.assertEqual((result["result"], result["tests"], result["skipped"]), (EVERY_TEST_HAS_A_LANE, 1, 3))

    def test_a_nested_folder_named_evidence_is_still_read(self):
        """The negative control: only the top of a project holds its record directories."""
        self.package()
        self.write("Examples/evidence/test_t.py", PYTHON.format(name="Live"))
        self.assertEqual(self.report({"tests": lane(*SUITE)})["result"], TESTS_WITHOUT_A_LANE)


class Declared(Project):
    def test_a_stated_selection_answers_for_a_lane_that_cannot_be_read(self):
        self.write("App/UITests/test_flow.py", PYTHON.format(name="Flow"))
        result = self.report({"ui": lane(*SCRIPT)}, selects={"ui": ["App/UITests/"]})
        self.assertEqual((result["result"], result["unreadLanes"]), (EVERY_TEST_HAS_A_LANE, {}))

    def test_a_stated_selection_that_misses_a_test_finds_it(self):
        self.write("App/UITests/test_flow.py", PYTHON.format(name="Flow"))
        result = self.report({"ui": lane(*SCRIPT)}, selects={"ui": []})
        self.assertEqual(result["result"], TESTS_WITHOUT_A_LANE)

    def test_a_selection_stated_for_no_lane_is_could_not_tell(self):
        self.package()
        result = self.report({"tests": lane(*SUITE)}, selects={"gone": []})
        self.assertEqual(result["result"], COULD_NOT_TELL)
        self.assertIn("gone", result["problems"][0])

    def test_engineering_json_refuses_a_malformed_setting(self):
        for bad in [{"skip": {"a/": ""}}, {"selects": {"x": "a/"}}, {"other": {}}, []]:
            with self.subTest(bad), self.assertRaisesRegex(ValueError, "testLanes"):
                config.parse(json.dumps({"schemaVersion": 1, "name": "P", "testLanes": bad}))
        config.parse(json.dumps({"schemaVersion": 1, "name": "P", "testLanes": {"skip": {"a/": "why"}, "selects": {"x": []}}}))

    def test_the_schema_names_the_setting(self):
        schema = json.loads((config.TOOLKIT_ROOT / "src/python/queuekeeper/queuekeeper.schema.json").read_text())
        self.assertEqual(set(schema["properties"]["testLanes"]["properties"]), {"skip", "selects"})


class Reading(Project):
    def selected(self, *command):
        return self.report({"lane": lane(*command)})

    def test_commands_that_run_no_test_select_none_and_are_read(self):
        self.write("App/AUITests/test_flow.py", PYTHON.format(name="Flow"))
        for command in (["python3", "scripts/qk", "docs", "check"], ["python3", "scripts/qk", "run", "--serial", "group"]):
            with self.subTest(command):
                self.assertEqual(self.selected(*command)["result"], TESTS_WITHOUT_A_LANE)

    def test_a_group_of_lanes_needs_no_reading(self):
        self.package()
        result = self.report({"tests": lane(*SUITE), "all": {"parallel": ["tests"]}})
        self.assertEqual((result["result"], result["unreadLanes"]), (EVERY_TEST_HAS_A_LANE, {}))

    def python(self):
        self.write("tests/test_a.py", "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n")

    def test_unittest_selects_by_start_directory_and_pattern(self):
        self.python()
        self.write("tools/test_b.py", "def test_y(): pass\n")
        for command in (["python3", "scripts/qk", "unittest", "-s", "tests", "--split", "test", "-v"],
                        ["python3", "scripts/qk", "unittest", "-s", "tests", "--split", "class", "--batch-size", "4"],
                        ["python3", "scripts/qk", "unittest", "-s", "tests", "--fail-fast", "-v"],
                        ["python3", "-B", "-m", "unittest", "discover", "-s", "tests", "-v"]):
            with self.subTest(command):
                self.assertEqual(self.selected(*command)["noLane"], ["tools/test_b.py: tools.test_b"])
        self.assertEqual(self.selected("python3", "scripts/qk", "unittest", "-s", "tests", "-p", "other*.py")["withLane"], 0)

    def test_unittest_discovery_does_not_reach_a_folder_that_is_no_package(self):
        self.python()
        self.write("tests/plain/test_c.py", "def test_z(): pass\n")
        self.write("tests/pack/__init__.py")
        self.write("tests/pack/test_d.py", "def test_z(): pass\n")
        result = self.selected("python3", "-m", "unittest", "discover", "-s", "tests")
        self.assertEqual(result["noLane"], ["tests/plain/test_c.py: tests.plain.test_c"])

    def test_eng_unittest_names_select_their_module(self):
        self.python()
        self.write("tests/test_b.py", "def test_y(): pass\n")
        result = self.selected("python3", "scripts/qk", "unittest", "-s", "tests", "test_a.T")
        self.assertEqual(result["noLane"], ["tests/test_b.py: tests.test_b"])

    def test_unadmitted_changes_nothing_of_what_qk_unittest_selects(self):
        """A preflight lane passes it, and the command line takes it out before the runner's parser (#702)."""
        self.python()
        self.write("tests/test_b.py", "def test_y(): pass\n")
        for command in (["qk", "unittest", "--unadmitted", "-s", "tests", "test_a"],
                        ["python3", "scripts/qk", "--project", ".", "unittest", "-s", "tests", "test_a", "--unadmitted"]):
            with self.subTest(command):
                result = self.selected(*command)
                self.assertEqual((result["unreadLanes"], result["noLane"]), ({}, ["tests/test_b.py: tests.test_b"]))
        # python3 -m unittest has no such option, so a lane that gives it one fails when run.
        self.assertEqual(self.selected("python3", "-m", "unittest", "discover", "--unadmitted")["result"], COULD_NOT_TELL)

    def test_a_name_pattern_cannot_be_read(self):
        self.python()
        self.assertEqual(self.selected("python3", "scripts/qk", "unittest", "-s", "tests", "-k", "x")["result"], COULD_NOT_TELL)

    def test_every_option_of_qk_unittest_that_selects_nothing_reads_as_a_plain_run(self):
        """The runner's own parser defines what is read, so a new option of a shape or a pace needs nothing here (#259)."""
        self.python()
        self.write("tools/test_b.py", "def test_y(): pass\n")
        for action in parallel.unittest_options():
            if parallel.UNITTEST_ROLES[action.dest] not in ("shape", "pace"): continue
            for option in action.option_strings:
                given = [option] if action.nargs == 0 else [option, str((action.choices or ["4"])[0])]
                with self.subTest(option=option):
                    result = self.selected("python3", "scripts/qk", "unittest", "-s", "tests", *given)
                    self.assertEqual(result["noLane"], ["tools/test_b.py: tools.test_b"])

    def test_an_option_of_qk_unittest_with_no_role_or_another_selection_cannot_be_read(self):
        self.python()
        command = ("python3", "scripts/qk", "unittest", "-s", "tests", "--split", "test")
        self.assertEqual(self.selected(*command)["result"], EVERY_TEST_HAS_A_LANE)
        for change in ({"split": "selection"}, {"split": None}):
            with self.subTest(change), patch.dict(parallel.UNITTEST_ROLES, change):
                if change["split"] is None: del parallel.UNITTEST_ROLES["split"]
                self.assertEqual(self.selected(*command)["result"], COULD_NOT_TELL)

    def test_a_python_file_named_for_tests_that_holds_none_is_no_test(self):
        self.write("tests/testing_support.py", "def helper(): pass\n")
        self.assertEqual(self.selected("qk", "docs", "check")["result"], NO_TESTS_FOUND)


class Doctor(Project):
    def doctor(self, lanes):
        (self.root / "queuekeeper.json").write_text(json.dumps({"schemaVersion": 1, "name": "P", "integration": "direct-main",
                                                                "lanes": lanes}))
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        with patch.object(cli.shutil, "which", return_value="/usr/bin/true"), \
                patch.object(cli, "source_identity", return_value={}), \
                patch.object(cli.remote, "compare_hosts", return_value={"errors": []}), \
                patch.object(cli, "fix_hosts", return_value={"errors": []}), \
                contextlib.redirect_stdout(StringIO()) as output:
            status = cli.main(["--project", str(self.root), "doctor"])
        return status, json.loads(output.getvalue())

    def test_doctor_states_every_test_has_a_lane(self):
        self.package()
        status, shown = self.doctor({"tests": {**lane(*SUITE), "timeout": 60}})
        self.assertEqual((status, shown["testLanes"]["result"]), (0, EVERY_TEST_HAS_A_LANE))
        self.assertFalse([w for w in shown["warnings"] if "belong to no lane" in w or "every test has a lane" in w])

    def test_doctor_warns_of_a_test_with_no_lane_and_still_exits_zero(self):
        """A warning, which changes no gate: whether this ever fails is the owner's to decide (#289)."""
        self.package()
        self.write("Examples/UITests/test_stale.py", PYTHON.format(name="Stale"))
        status, shown = self.doctor({"tests": {**lane(*SUITE), "timeout": 60}})
        self.assertEqual((status, shown["testLanes"]["result"]), (0, TESTS_WITHOUT_A_LANE))
        self.assertTrue(any("belong to no lane" in w and "test_stale" in w for w in shown["warnings"]))

    def test_doctor_notes_when_a_stock_launcher_copy_differs(self):
        source = config.TOOLKIT_ROOT / "scripts/qk"
        stock = source.read_text()
        for name, launcher, should_note in (
            ("older", stock + "\n# a difference\n", True),
            ("current", stock, False),
            ("custom", "#!/bin/sh\nexec qk \"$@\"\n", False),
        ):
            with self.subTest(name=name):
                self.write("scripts/qk", launcher)
                status, shown = self.doctor({"gate": {**lane("/usr/bin/true"), "timeout": 60}})
                self.assertEqual(status, 0)
                notes = [note for note in shown["notes"] if note.startswith("scripts/qk differs")]
                self.assertEqual(bool(notes), should_note)
                if should_note:
                    self.assertIn(str(source), notes[0])
                self.assertEqual((self.root / "scripts/qk").read_text(), launcher)

    def test_doctor_reports_changes_in_the_loaded_main_checkout_as_a_warning(self):
        with patch.object(cli, "TOOLKIT_ROOT", self.root):
            status, shown = self.doctor({"gate": {**lane("/usr/bin/true"), "timeout": 60}})
        self.assertEqual(status, 0)
        self.assertTrue(any("main checkout has uncommitted changes" in warning for warning in shown["warnings"]))

    def test_doctor_keeps_could_not_tell_apart_from_a_pass(self):
        self.package()
        self.write("Examples/UITests/test_stale.py", PYTHON.format(name="Stale"))
        status, shown = self.doctor({"ui": {**lane(*SCRIPT), "timeout": 60}})
        self.assertEqual((status, shown["testLanes"]["result"]), (0, COULD_NOT_TELL))
        self.assertTrue(any("could not tell" in w for w in shown["warnings"]))


class ThisRepository(unittest.TestCase):
    def test_the_toolkits_python_tests_are_read_as_its_gate_selects_them(self):
        root = config.TOOLKIT_ROOT
        modules = [path.relative_to(root).as_posix() for path in (root / "tests").rglob("test_*.py")]
        result = lane_coverage.report(root, config.load(root), tracked=modules)
        self.assertEqual((result["result"], result["withLane"]), (EVERY_TEST_HAS_A_LANE, len(modules)))
        self.assertNotIn("repository-rules", result["unreadLanes"])


class PluginReader(plugins.TestReader):
    """A language of a plugin's: a file NAME.spec is one test, and `spec PATH` runs those under PATH."""
    def source(self, path): return path.endswith(".spec")
    def holds(self, text): return "it" in text
    def tests(self, sources): return {lane_coverage.Test("spec", path, path) for path, text in sources.items() if "it" in text}

    def selection(self, root, words):
        if words[0] == "qk": return lane_coverage.NOTHING if words[1] == "spec-lint" else None
        if words[0] != "spec": return None
        if len(words) < 2: raise lane_coverage.Unread("it names no folder")
        return lane_coverage.Selection(lambda test: test.kind == "spec" and lane_coverage.under(test.path, words[1]), False)


class Plugins(Project):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(plugins, "TEST_READERS", [PluginReader()]))
        self.write("a/x.spec", "it")
        self.write("b/y.spec", "it")

    def test_a_plugins_tests_and_commands_are_read_beside_the_cores(self):
        self.package()
        result = self.report({"python": lane(*SUITE), "spec": lane("spec", "a"), "lint": lane("python3", "scripts/qk", "spec-lint")})
        self.assertEqual((result["result"], result["tests"], result["noLane"]), (TESTS_WITHOUT_A_LANE, 3, ["b/y.spec: b/y.spec"]))

    def test_a_command_the_plugin_cannot_read_is_could_not_tell_and_a_record_is_counted(self):
        result = self.report({"spec": lane("spec")}, skip={"b/": "kept"})
        self.assertEqual((result["result"], result["skipped"], result["unreadLanes"]), (COULD_NOT_TELL, 1, {"spec": "it names no folder"}))

    def test_a_plugins_reader_gets_its_runners_words_without_unadmitted(self):
        given = []
        class Reader(PluginReader):
            def selection(self, root, words):
                given.append(words)
                return lane_coverage.NOTHING
        with patch.object(plugins, "TEST_READERS", [Reader()]), patch.object(plugins, "RUNNERS", {("spec", "test")}):
            for words in (["spec", "test", "--unadmitted", "a"], ["spec", "test", "--", "--unadmitted"],
                          ["spec", "lint", "--unadmitted"]):
                lane_coverage.read_command(self.root, ["qk", *words])
        self.assertEqual(given, [["qk", "spec", "test", "a"], ["qk", "spec", "test", "--", "--unadmitted"],
                                 ["qk", "spec", "lint", "--unadmitted"]])

    def test_without_the_plugin_its_command_is_unread_and_never_a_pass(self):
        with patch.object(plugins, "TEST_READERS", []):
            result = self.report({"spec": lane("spec", "a"), "lint": lane("qk", "spec-lint")})
        self.assertEqual((result["tests"], sorted(result["unreadLanes"])), (0, ["lint", "spec"]))
        self.assertNotEqual(result["result"], EVERY_TEST_HAS_A_LANE)


if __name__ == "__main__":
    unittest.main()
