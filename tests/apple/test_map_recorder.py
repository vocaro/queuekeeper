"""The Apple plugin's recorder for the function map (vocaro/queuekeeper#491)."""
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import textwrap
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[2] / "src/python"
sys.path.insert(0, str(SOURCE))
from queuekeeper import function_map, plugins
from queuekeeper_apple import map_recorder
import host_isolation

# What `llvm-cov export` prints for a package: a function is {"name", "count", "filenames", "regions"}, a region
# [first line, first column, last line, last column, count, file, expanded file, kind], a kind of 0 being code.
def exported(root):
    return {"data": [{"functions": [
        {"name": "$s4Toy5CacheV5evictyS2iF", "count": 1, "filenames": [f"{root}/Sources/Toy/Toy.swift"],
         "regions": [[4, 5, 6, 6, 1, 0, 0, 0], [5, 9, 5, 20, 1, 0, 0, 0]]},
        {"name": "$s4Toy5CacheV3hitySbSiF", "count": 0, "filenames": [f"{root}/Sources/Toy/Toy.swift"],
         "regions": [[7, 5, 9, 6, 0, 0, 0, 0]]},
        {"name": "$s4Toy6helperyyF", "count": 2, "filenames": [f"{root}/.build/checkouts/Dep/Dep.swift"],
         "regions": [[1, 1, 3, 2, 2, 0, 0, 0]]},
        {"name": "$s4Toy7outsideyyF", "count": 2, "filenames": ["/elsewhere/Other.swift"],
         "regions": [[1, 1, 3, 2, 2, 0, 0, 0]]},
        {"name": "$s4Toy9expansionyyF", "count": 2, "filenames": [f"{root}/Sources/Toy/Toy.swift"],
         "regions": [[2, 1, 2, 9, 2, 0, 1, 1]]}]}]}


class Entered(unittest.TestCase):
    def test_the_functions_with_a_count_and_the_lines_of_their_own_code_regions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = os.path.realpath(directory)
            self.assertEqual(map_recorder.entered(exported(root), root),
                             {("Sources/Toy/Toy.swift", "$s4Toy5CacheV5evictyS2iF", 4, 6)})


class Whole(unittest.TestCase):
    def test_the_files_a_build_reads_whole_run_the_whole_lane(self):
        for path in ("Package.swift", "App/Package.swift", "Package.resolved", "App.xcodeproj/project.pbxproj",
                     "App.xcworkspace/contents.xcworkspacedata", "Config/Base.xcconfig", "Sources/Toy/Resources/a.json",
                     "Sources/Toy/Assets.xcassets/Contents.json", "Sources/Toy/Main.storyboard", "Sources/Toy/Info.plist",
                     "Sources/Toy/en.lproj/Localizable.strings", "Package@swift-5.9.swift", "project.yml"):
            self.assertTrue(map_recorder.runs_whole(path), path)

    def test_source_and_other_files_do_not(self):
        for path in ("Sources/Toy/Toy.swift", "Tests/ToyTests/ToyTests.swift", "scripts/qk", "README.md"):
            self.assertFalse(map_recorder.runs_whole(path), path)


class Recorder(unittest.TestCase):
    def setUp(self):
        self.recorder = map_recorder.AppleRecorder()

    def test_it_records_a_lane_that_runs_qk_xctest_and_no_other(self):
        for command, expected in ((["qk", "apple", "xctest", "-j", "4"], True), (["python3", "scripts/qk", "apple", "xctest"], True),
                                  (["qk", "apple", "xctest", "--record-map", "x"], False), (["qk", "unittest"], False),
                                  (["qk", "apple", "simulator-tests", "--scheme", "S"], False), (["swift", "test"], False)):
            self.assertEqual(self.recorder.records({"command": command, "testMap": True}), expected, command)

    def test_the_plugin_adds_it_after_the_core_s_and_once(self):
        with patch.object(plugins, "TEST_RECORDERS", []):
            map_recorder.register()
            map_recorder.register()
            self.assertEqual([type(each) for each in plugins.TEST_RECORDERS], [map_recorder.AppleRecorder,
                                                                            map_recorder.SimulatorRecorder])
            lane = {"command": ["qk", "apple", "xctest"], "testMap": True}
            self.assertIsInstance(function_map.recorder_of(lane), map_recorder.AppleRecorder)

    def test_it_asks_qk_xctest_to_record_into_the_results_folder(self):
        self.assertEqual(self.recorder.arguments({}, "/r"), ["--record-map", "/r/" + map_recorder.FOLDER])

    def test_a_narrowed_run_skips_the_classes_the_map_says_the_change_misses(self):
        self.assertEqual(self.recorder.selection({}, ["T.A"], ["T.B", "T.C"]),
                         ["--skip-class", "T.B", "--skip-class", "T.C"])

    def test_it_runs_the_whole_lane_for_a_project_file(self):
        self.assertTrue(self.recorder.runs_whole("App.xcodeproj/project.pbxproj"))


TOOLS = textwrap.dedent("""
    import json, os, sys
    _, tool, *rest = sys.argv
    if tool == "llvm-profdata":
        open(rest[rest.index("-o") + 1], "w").write("merged")
        open(os.environ["FAKE_ROOT"] + "/merges.jsonl", "a").write(json.dumps(rest) + "\\n")
    elif tool == "llvm-cov":
        profile = next(word for word in rest if word.startswith("-instr-profile=")).split("=", 1)[1]
        print(open(os.environ["FAKE_EXPORT"]).read())
        open(os.environ["FAKE_ROOT"] + "/exports", "a").write(profile + "\\n")
    else: sys.exit(2)
""")


class Read(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(os.path.realpath(self.directory.name))
        tools = self.root / "tools"
        tools.mkdir()
        (tools / "xcrun").write_text(f"#!{sys.executable}\n{TOOLS}")
        host_isolation.executable(tools / "xcrun")
        self.package = self.root / "package"
        (self.package / "Sources/Toy").mkdir(parents=True)
        self.results = self.root / "results"
        self.folder = self.results / map_recorder.FOLDER
        self.folder.mkdir(parents=True)
        (self.root / "export.json").write_text(json.dumps(exported(str(self.package))))
        patcher = patch.dict(os.environ, {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "FAKE_ROOT": str(self.root),
                                          "FAKE_EXPORT": str(self.root / "export.json")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def manifest(self, classes):
        (self.folder / "manifest.json").write_text(json.dumps({"version": 1, "classes": classes}))

    def test_each_class_has_the_functions_its_profile_entered_with_their_lines(self):
        for name in ("Toy.EvictTests", "Toy.HitTests"): (self.folder / f"{name}.profraw").write_text("raw")
        self.manifest({name: {"profile": f"{name}.profraw", "binary": "/b/Toy", "package": str(self.package)}
                       for name in ("Toy.EvictTests", "Toy.HitTests")})
        recorded = self.recorder().read({}, self.results)
        self.assertEqual(sorted(recorded), ["Toy.EvictTests", "Toy.HitTests"])
        self.assertEqual(recorded["Toy.EvictTests"]["functions"],
                         [("Sources/Toy/Toy.swift", "$s4Toy5CacheV5evictyS2iF", 4, 6)])
        self.assertFalse(recorded["Toy.EvictTests"]["opaque"])
        # What the core takes as a map.
        found = function_map.assemble(function_map.normalize(recorded))
        self.assertEqual(found["ranges"], [[4, 6]])

    def test_a_swift_testing_suite_merges_the_profile_of_each_process_its_run_started(self):
        (self.folder / "Toy.CacheSuite-11.profraw").write_text("raw")
        (self.folder / "Toy.CacheSuite-12.profraw").write_text("")
        (self.folder / "Toy.CacheSuite-13.profraw").write_text("raw")
        self.manifest({"Toy.CacheSuite": {"profile": "Toy.CacheSuite-%p.profraw", "binary": "/b/Toy",
                                          "package": str(self.package)},
                       "Toy.free()": {"profile": "Toy.free()-%p.profraw", "binary": "/b/Toy", "package": str(self.package)}})
        recorded = self.recorder().read({}, self.results)
        self.assertEqual(recorded["Toy.CacheSuite"]["functions"],
                         [("Sources/Toy/Toy.swift", "$s4Toy5CacheV5evictyS2iF", 4, 6)])
        self.assertFalse(recorded["Toy.CacheSuite"]["opaque"])
        # A function outside a suite whose process left no profile always runs.
        self.assertEqual(recorded["Toy.free()"], {"functions": [], "opaque": True})
        merged = [json.loads(line) for line in (self.root / "merges.jsonl").read_text().splitlines()]
        self.assertEqual([sorted(Path(each).name for each in call if each.endswith(".profraw")) for call in merged],
                         [["Toy.CacheSuite-11.profraw", "Toy.CacheSuite-13.profraw"]])

    def test_a_class_with_no_profile_always_runs(self):
        self.manifest({"Toy.GoneTests": {"profile": "Toy.GoneTests.profraw", "binary": "/b/Toy", "package": str(self.package)}})
        recorded = self.recorder().read({}, self.results)
        self.assertEqual(recorded, {"Toy.GoneTests": {"functions": [], "opaque": True}})

    def test_a_run_that_left_no_recording_records_no_map(self):
        self.assertIsNone(self.recorder().read({}, self.root / "empty"))

    def test_an_unreadable_manifest_is_refused(self):
        (self.folder / "manifest.json").write_text("{")
        with self.assertRaises(ValueError): self.recorder().read({}, self.results)

    def recorder(self):
        recorder = map_recorder.AppleRecorder()
        # git is not needed to find the package's top: it is its own repository root here.
        patcher = patch.object(map_recorder, "toplevel", lambda package: package)
        patcher.start()
        self.addCleanup(patcher.stop)
        return recorder


class SimulatorRecorder(unittest.TestCase):
    def test_recording_and_selection_follow_the_xcode_argument_separator(self):
        recorder = map_recorder.SimulatorRecorder()
        for command in (["qk", "apple", "simulator-tests"], ["qk", "apple", "simulator-tests", "--"]):
            lane = {"command": command, "testMap": True}
            self.assertTrue(recorder.records(lane))
            self.assertEqual(recorder.arguments(lane, "/r"), ["--record-map", "/r/function-map"])
            self.assertEqual(recorder.selection("gate", ["Tests/A"], ["Tests/B"]), ["--skip-class", "Tests/B"])
        for option in ("--shards=4", "--voiceover", "--repeat", "--build-only", "-only-testing:Tests/A",
                       "--device-test-arg=iPhone-17-Pro=-skip-testing:Tests/A"):
            self.assertFalse(recorder.records({"command": ["qk", "apple", "simulator-tests", option]}))

    def test_recorded_swift_change_selects_the_unit_that_entered_it(self):
        recorder = map_recorder.SimulatorRecorder()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*words):
                return subprocess.run(["git", "-C", directory, *words], capture_output=True, text=True,
                                      check=True).stdout.strip()
            git("init", "-q")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            source = root / "Source.swift"
            source.write_text("func alpha() {\n    first()\n}\nfunc beta() {\n    second()\n}\n")
            git("add", "Source.swift")
            git("commit", "-qm", "first")
            found = function_map.assemble(function_map.normalize({
                "Tests/A": {"functions": [["Source.swift", "alpha", 1, 3]]},
                "Tests/B": {"functions": [["Source.swift", "beta", 4, 6]]}}))
            found["commit"] = git("rev-parse", "HEAD")
            source.write_text(source.read_text().replace("second()", "changed()"))
            git("commit", "-qam", "change")
            choice = function_map.choose_recorded(root, "gate", git("rev-parse", "HEAD"), recorder,
                                                  lambda _: False, found=found)
            self.assertEqual(choice["names"], ["Tests/B"])
            self.assertEqual(choice["arguments"], ["--skip-class", "Tests/A"])
            (root / "Package.swift").write_text("// changed package\n")
            git("add", "Package.swift")
            git("commit", "-qm", "package")
            with self.assertRaises(function_map.Whole):
                function_map.choose_recorded(root, "gate", git("rev-parse", "HEAD"), recorder,
                                             lambda _: False, found=found)

    def test_simulator_recording_reads_the_map_and_falls_back_without_one(self):
        from queuekeeper_apple.simulators import recording
        recorder = map_recorder.SimulatorRecorder()
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(recorder.read({}, directory))
            folder = Path(directory) / map_recorder.FOLDER
            folder.mkdir()
            classes = {"Tests/A": {"functions": [["Sources/X.swift", "f", 1, 3]], "opaque": False}}
            (folder / recording.MANIFEST).write_text(json.dumps(classes))
            self.assertEqual(recorder.read({}, directory), classes)

    def test_simulator_coverage_reads_xcodes_profile_before_derived_data_is_removed(self):
        from queuekeeper_apple.simulators import recording
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            scratch = root / "scratch"
            scratch.mkdir()
            (scratch / "Coverage.profdata").touch()
            report = {"targets": [{"coveredLines": 2, "buildProductPath": str(root / "Toy"),
                                   "files": [{"coveredLines": 2, "path": str(root / "Sources/Toy/Toy.swift")}]}]}
            with patch.object(map_recorder, "tool", side_effect=[json.dumps(report), "", json.dumps(exported(str(root)))]) as tool:
                found = recording.functions(root / "result.xcresult", scratch, root)
            self.assertEqual(found, {"functions": [("Sources/Toy/Toy.swift", "$s4Toy5CacheV5evictyS2iF", 4, 6)],
                                     "opaque": False})
            self.assertEqual(tool.call_args_list[1].args[:2], ("llvm-profdata", "merge"))
            self.assertEqual(tool.call_args_list[2].args[:2], ("llvm-cov", "export"))
            report["targets"][0]["files"].append({"coveredLines": 1, "path": str(root / "Sources/Missing.swift")})
            with patch.object(map_recorder, "tool", side_effect=[json.dumps(report), "", json.dumps(exported(str(root)))]):
                self.assertTrue(recording.read(root / "result.xcresult", scratch, root, lambda _: None)["opaque"])
            with patch.object(map_recorder, "tool", return_value=json.dumps({"targets": []})):
                self.assertTrue(recording.read(root / "result.xcresult", scratch, root, lambda _: None)["opaque"])


if __name__ == "__main__":
    unittest.main()
