"""The Android recorder of the function map (queuekeeper_android.coverage, vocaro/queuekeeper#492)."""
import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import zipfile
from unittest.mock import patch

import host_isolation  # noqa: F401
from queuekeeper import function_map, plugins
from queuekeeper_android import coverage, emulator_tests

# com/x/Foo.java compiled by javac -g: Foo() has lines 3 and 4, alpha(I)I 7 and 8, beta()I 12 (the file's lines 6-9, 11-13).
FOO = base64.b64decode("yv66vgAAAEEAGgoAAgADBwAEDAAFAAYBABBqYXZhL2xhbmcvT2JqZWN0AQAGPGluaXQ+AQADKClWCQAIAAkHAAoMAAsADAEACWNvbS94L0ZvbwEABGJhc2UBAAFJAQAEQ29kZQEAD0xpbmVOdW1iZXJUYWJsZQEAEkxvY2FsVmFyaWFibGVUYWJsZQEABHRoaXMBAAtMY29tL3gvRm9vOwEABWFscGhhAQAEKEkpSQEAAXgBAAF5AQAEYmV0YQEAAygpSQEAClNvdXJjZUZpbGUBAAhGb28uamF2YQAhAAgAAgAAAAEAAAALAAwAAAADAAEABQAGAAEADQAAADgAAgABAAAACiq3AAEqBLUAB7EAAAACAA4AAAAKAAIAAAADAAQABAAPAAAADAABAAAACgAQABEAAAABABIAEwABAA0AAABNAAIAAwAAAAsbKrQAB2A9HAVorAAAAAIADgAAAAoAAgAAAAcABwAIAA8AAAAgAAMAAAALABAAEQAAAAAACwAUAAwAAQAHAAQAFQAMAAIAAQAWABcAAQANAAAALQABAAEAAAADEAesAAAAAgAOAAAABgABAAAADAAPAAAADAABAAAAAwAQABEAAAABABgAAAACABk=")
REPORT = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<!DOCTYPE report PUBLIC "-//JACOCO//DTD Report 1.1//EN" "report.dtd">
<report name="x"><package name="com/x"><class name="com/x/Foo" sourcefilename="Foo.java">
<method name="&lt;init&gt;" desc="()V" line="3"><counter type="INSTRUCTION" missed="0" covered="9"/></method>
<method name="alpha" desc="(I)I" line="7"><counter type="INSTRUCTION" missed="0" covered="7"/></method>
<method name="beta" desc="()I" line="12"><counter type="INSTRUCTION" missed="3" covered="0"/></method>
</class></package></report>
"""


def git(root, *words):
    return subprocess.run(["git", "-C", str(root), *words], capture_output=True, text=True, check=True).stdout.strip()


class ClassFiles(unittest.TestCase):
    def test_a_class_file_s_line_tables_are_read_by_method(self):
        found = coverage.parse_class(FOO)
        self.assertEqual(found["methods"][("alpha", "(I)I")], [7, 8])
        self.assertEqual(found["methods"][("beta", "()I")], [12])
        self.assertEqual(found["methods"][("<init>", "()V")], [3, 4])
        self.assertIsNone(found["smap"])

    def test_what_is_no_class_file_is_refused(self):
        for data in (b"", b"not a class", FOO[:40]):
            with self.subTest(data=data[:8]), self.assertRaises(coverage.Unreadable):
                coverage.parse_class(data)

    def test_an_smap_places_inlined_lines_in_the_file_they_came_from(self):
        text = "SMAP\nFoo.kt\nKotlin\n*S Kotlin\n*F\n+ 1 Foo.kt\ncom/x/Foo\n+ 2 Util.kt\ncom/x/UtilKt\n*L\n1#1,20:1\n" \
               "5#2,3:30\n*E\n"
        smap = coverage.Smap(text)
        self.assertEqual(smap.place(7), (1, 7))
        self.assertEqual(smap.place(30), (2, 5))
        self.assertEqual(smap.place(32), (2, 7))
        self.assertIsNone(smap.place(33))
        self.assertEqual(smap.files[2], ("Util.kt", "com/x"))
        with self.assertRaises(coverage.Unreadable): coverage.Smap("nope")


class Functions(unittest.TestCase):
    def test_a_covered_method_spans_the_lines_of_its_table_in_the_source_file(self):
        sources = coverage.Sources("/x", ["app/src/main/java/com/x/Foo.java", "app/src/main/java/com/y/Foo.java"])
        found, opaque = coverage.functions("com/x/Foo", ("Foo.java", [("alpha", "(I)I")]), coverage.parse_class(FOO), sources)
        self.assertEqual(found, [["app/src/main/java/com/x/Foo.java", "com.x.Foo.alpha(I)I", 7, 8]])
        self.assertFalse(opaque)

    def test_a_source_file_the_checkout_holds_twice_makes_the_class_opaque(self):
        sources = coverage.Sources("/x", ["a/com/x/Foo.java", "b/com/x/Foo.java"])
        self.assertTrue(coverage.functions("com/x/Foo", ("Foo.java", [("beta", "()I")]), coverage.parse_class(FOO),
                                           sources)[1])

    def test_generated_code_is_left_out(self):
        self.assertEqual(coverage.functions("com/x/Foo", ("Foo.java", [("beta", "()I")]), coverage.parse_class(FOO),
                                            coverage.Sources("/x", [])), ([], False))

    def test_inlined_lines_become_a_function_of_the_file_they_came_from(self):
        smap = "SMAP\nFoo.kt\nKotlin\n*S Kotlin\n*F\n+ 1 Foo.kt\ncom/x/Foo\n+ 2 Util.kt\ncom/x/UtilKt\n*L\n1#1,20:1\n" \
               "5#2,3:30\n*E\n"
        classfile = {"smap": smap, "methods": {("run", "()V"): [10, 11, 30, 31]}}
        sources = coverage.Sources("/x", ["m/com/x/Foo.kt", "m/com/x/Util.kt"])
        found, opaque = coverage.functions("com/x/Foo", ("Foo.kt", [("run", "()V")]), classfile, sources)
        self.assertEqual(sorted(found), [["m/com/x/Foo.kt", "com.x.Foo.run()V", 10, 11],
                                         ["m/com/x/Util.kt", "com.x.Foo.run()V (inlined from file 2)", 5, 6]])
        self.assertFalse(opaque)


class Reading(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve() / "repo"
        source = self.root / "app/src/main/java/com/x"
        source.mkdir(parents=True)
        (source / "Foo.java").write_text("".join(f"line {n}\n" for n in range(1, 16)))
        tests = self.root / "app/src/androidTest/java/com/x"
        tests.mkdir(parents=True)
        (tests / "FooTest.java").write_text("test\n")
        (tests / "OtherTest.java").write_text("test\n")
        classes = self.root / "app/build/tmp/kotlin-classes/debug/com/x"
        classes.mkdir(parents=True)
        (classes / "Foo.class").write_bytes(FOO)
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "add", "-A", "-f")
        git(self.root, "commit", "-q", "-m", "first")
        self.first = git(self.root, "rev-parse", "HEAD")
        self.results = Path(self.directory.name) / "results"
        self.folder = self.results / coverage.FOLDER
        self.folder.mkdir(parents=True)
        (self.folder / "0000.ec").write_bytes(b"x")
        (self.folder / coverage.MANIFEST).write_text(json.dumps({
            "version": 1, "root": str(self.root), "classfiles": [str(self.root / "app/build/tmp/kotlin-classes/debug")],
            "classes": {"com.x.FooTest": "0000.ec", "com.x.OtherTest": None}}))
        self.lane = {"command": ["python3", "scripts/qk", "android", "emulator-tests"], "testMap": True}

    def read(self):
        def fake(cli, execution, classfiles, destination): Path(destination).write_text(REPORT)
        with patch.object(coverage, "jacoco_cli", return_value=Path("/jacococli.jar")), \
                patch.object(coverage, "report", fake):
            return coverage.Recorder().read(self.lane, self.results)

    def test_a_lane_that_runs_emulator_tests_records_and_others_do_not(self):
        found = coverage.Recorder()
        self.assertTrue(found.records(self.lane))
        self.assertFalse(found.records({"command": ["./gradlew", "test"], "testMap": True}))
        self.assertFalse(found.records({"command": [*self.lane["command"], "--record-coverage=x"]}))
        self.assertEqual(found.arguments(self.lane, "/r"), ["--record-coverage", "/r/" + coverage.FOLDER])

    def test_it_is_the_lane_s_recorder_once_the_plugin_registers_it(self):
        with patch.object(plugins, "TEST_RECORDERS", []):
            coverage.register()
            coverage.register()
            self.assertEqual(len(plugins.TEST_RECORDERS), 1)
            self.assertIs(function_map.recorder_of(self.lane), plugins.TEST_RECORDERS[0])

    def test_a_class_s_covered_methods_are_its_functions_and_a_class_with_no_coverage_is_opaque(self):
        found = self.read()
        self.assertEqual(found["com.x.FooTest"]["functions"], [
            ["app/src/main/java/com/x/Foo.java", "com.x.Foo.<init>()V", 3, 4],
            ["app/src/main/java/com/x/Foo.java", "com.x.Foo.alpha(I)I", 7, 8]])
        self.assertEqual(found["com.x.FooTest"]["files"], ["app/src/androidTest/java/com/x/FooTest.java"])
        self.assertFalse(found["com.x.FooTest"]["opaque"])
        self.assertTrue(found["com.x.OtherTest"]["opaque"])
        self.assertEqual(function_map.normalize(found).keys(), found.keys())

    def test_a_gradle_classpath_jar_supplies_the_compiled_line_tables(self):
        manifest = json.loads((self.folder / coverage.MANIFEST).read_text())
        jar = self.root / "app/build/classes.jar"
        with zipfile.ZipFile(jar, "w") as archive:
            archive.writestr("com/x/Foo.class", FOO)
        manifest["classfiles"] = [str(jar)]
        (self.folder / coverage.MANIFEST).write_text(json.dumps(manifest))
        self.assertFalse(self.read()["com.x.FooTest"]["opaque"])

    def test_jacoco_class_id_mismatch_is_refused(self):
        completed = subprocess.CompletedProcess([], 0, "[WARN] Execution data for class Foo does not match.", "")
        with patch.object(coverage.sdk, "java_home", return_value="/jdk"), \
                patch.object(coverage.subprocess, "run", return_value=completed):
            with self.assertRaisesRegex(ValueError, "does not match"):
                coverage.report("cli.jar", "class.exec", [], "report.xml")

    def test_what_is_not_a_recording_is_no_map(self):
        (self.folder / coverage.MANIFEST).write_text("[")
        with self.assertRaises(ValueError): self.read()
        (self.folder / coverage.MANIFEST).unlink()
        self.assertIsNone(self.read())

    def test_without_jacoco_s_command_line_the_run_records_no_map(self):
        with patch.dict(os.environ, {coverage.CLI_VARIABLE: "/nowhere.jar"}), self.assertRaises(ValueError):
            coverage.jacoco_cli()
        with patch.dict(os.environ, {}, clear=True), patch.object(coverage, "GRADLE_CACHE", "/nowhere"), \
                self.assertRaises(ValueError):
            coverage.jacoco_cli()
        with patch.object(coverage, "jacoco_cli", side_effect=ValueError("none")), self.assertRaises(ValueError):
            coverage.Recorder().read(self.lane, self.results)

    def reach(self, edit, path="app/src/main/java/com/x/Foo.java"):
        classes = function_map.normalize(self.read())
        found = function_map.assemble(classes)
        found["commit"] = self.first
        git(self.root, "checkout", "-q", "--detach", self.first)
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        lines = file.read_text().splitlines(keepends=True) if file.exists() else []
        file.write_text("".join(edit(lines)))
        git(self.root, "add", "-A", "-f")
        git(self.root, "commit", "-q", "-m", "change")
        head = git(self.root, "rev-parse", "HEAD")
        reach = function_map.Reach(found, self.root, self.first, head, lambda unread: False, {})
        reach.run(function_map.changed_files(self.root, self.first, head))
        return set(reach.chosen)

    def test_a_change_inside_a_function_reaches_its_class_and_the_opaque_one(self):
        # OtherTest could not be traced, so it always runs; FooTest entered alpha.
        self.assertEqual(self.reach(lambda lines: [*lines[:6], "changed\n", *lines[7:]]).intersection({"com.x.FooTest"}),
                         {"com.x.FooTest"})

    def test_a_change_to_the_signature_line_or_a_property_falls_back_to_every_class_in_the_file(self):
        for index in (5, 3):   # alpha's signature, and the field's line
            with self.subTest(line=index + 1):
                self.assertIn("com.x.FooTest", self.reach(lambda lines: [*lines[:index], "changed\n", *lines[index + 1:]]))

    def test_the_project_s_resources_manifest_and_build_files_run_the_whole_lane(self):
        for path in ("app/src/main/res/values/strings.xml", "app/src/main/AndroidManifest.xml", "app/build.gradle.kts",
                     "gradle/libs.versions.toml", "app/proguard-rules.pro", "app/src/main/proto/a.proto",
                     "app/schemas/db/1.json", "app/src/main/java/com/x/Unseen.kt"):
            with self.subTest(path=path), self.assertRaises(function_map.Whole):
                self.reach(lambda lines: ["x\n"], path)

    def test_a_changed_test_reaches_its_own_class(self):
        self.assertIn("com.x.FooTest", self.reach(lambda lines: ["changed\n"], "app/src/androidTest/java/com/x/FooTest.java"))

    def choose(self, path, edit):
        classes = self.read()
        classes["com.x.OtherTest"] = {"functions": [["app/src/main/java/com/x/Bar.java", "com.x.Bar.run()V", 3, 4]],
                                      "opaque": False}
        found = function_map.assemble(function_map.normalize(classes))
        found["commit"] = self.first
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        lines = file.read_text().splitlines(keepends=True) if file.exists() else []
        file.write_text("".join(edit(lines)))
        git(self.root, "add", "-A", "-f")
        git(self.root, "commit", "-q", "-m", "change")
        return function_map.choose_recorded(self.root, "androidTest", git(self.root, "rev-parse", "HEAD"),
                                            coverage.Recorder(), lambda unread: False, found=found)

    def test_a_change_inside_a_function_runs_its_classes_and_skips_the_classes_that_never_entered_it(self):
        choice = self.choose("app/src/main/java/com/x/Foo.java", lambda lines: [*lines[:6], "changed\n", *lines[7:]])
        self.assertEqual(choice["names"], ["com.x.FooTest"])
        self.assertEqual(choice["arguments"], ["--skip-class", "com.x.OtherTest"])

    def test_a_change_the_map_cannot_place_runs_the_whole_lane(self):
        for path in ("app/src/main/AndroidManifest.xml", "app/build.gradle.kts", "app/src/main/res/values/a.xml",
                     "gradle/wrapper/gradle-wrapper.properties", "app/src/main/java/com/x/Unseen.kt"):
            with self.subTest(path=path), self.assertRaises(function_map.Whole):
                self.choose(path, lambda lines: ["x\n"])

    def test_the_build_s_own_files_run_whole_and_sources_do_not(self):
        for path in ("app/src/main/AndroidManifest.xml", "app/build.gradle", "build.gradle.kts", "settings.gradle.kts",
                     "gradle/libs.versions.toml", "gradle/wrapper/gradle-wrapper.jar", "gradle.properties",
                     "app/proguard-rules.pro", "app/src/main/res/layout/a.xml", "app/src/main/assets/a.json",
                     "app/schemas/db/1.json", "app/src/main/proto/a.proto"):
            self.assertTrue(coverage.runs_whole(path), path)
        for path in ("app/src/main/java/com/x/Foo.kt", "app/src/androidTest/java/com/x/FooTest.java", "README.md"):
            self.assertFalse(coverage.runs_whole(path), path)

    def test_a_narrowed_run_skips_the_classes_the_map_says_the_change_misses(self):
        self.assertEqual(coverage.Recorder().selection(self.lane, ["a.A"], ["a.B", "a.C"]),
                         ["--skip-class", "a.B", "--skip-class", "a.C"])
        self.assertEqual(coverage.Recorder().selection(self.lane, ["a.A"], []), [])


class Running(unittest.TestCase):
    def test_the_build_turns_coverage_on_from_a_script_of_its_own_not_the_projects_files(self):
        script = emulator_tests.coverage_script()
        self.assertIn("enableAndroidTestCoverage = true", script)
        self.assertIn("com.android.application", script)

    def test_recording_is_one_whole_run_of_one_emulator(self):
        with tempfile.TemporaryDirectory() as project:
            for arguments in (["--shards", "2"], ["--repeat", "2"], ["--class", "a.B"]):
                with self.subTest(arguments=arguments), self.assertRaises(SystemExit):
                    emulator_tests.parse(["--record-coverage", "x", "--pool", "P", "--owner", "me", *arguments],
                                         Path(project))
            args = emulator_tests.parse(["--record-coverage", "x", "--pool", "P", "--owner", "me"], Path(project))
            self.assertEqual(args.record_coverage, Path("x"))

    def test_skipped_classes_reach_the_runner_as_one_notclass_argument(self):
        with tempfile.TemporaryDirectory() as project:
            args = emulator_tests.parse(["--pool", "P", "--owner", "me", "--skip-class", "a.B", "--skip-class", "a.C",
                                         "--skip-class", "a.B", "--argument", "notClass=a.D"], Path(project))
            self.assertEqual(args.arguments, {"notClass": "a.D,a.B,a.C"})
            plain = emulator_tests.parse(["--pool", "P", "--owner", "me"], Path(project))
            self.assertNotIn("notClass", plain.arguments)
            with self.assertRaises(SystemExit):
                emulator_tests.parse(["--record-coverage", "x", "--pool", "P", "--owner", "me", "--skip-class", "a.B"],
                                     Path(project))
            fake = type("Process", (), {"stdout": [], "wait": lambda self: 0, "kill": lambda self: None,
                                        "__enter__": lambda self: self, "__exit__": lambda self, *each: None})()
            run = emulator_tests.Run(type("Args", (), {"arguments": args.arguments, "test_timeout": 60, "logs": Path(project)})(), Path(project))
            with patch.object(emulator_tests.subprocess, "Popen", return_value=fake) as popen, \
                    patch.object(emulator_tests.sdk, "tool", return_value="adb"), \
                    patch.object(emulator_tests.sdk, "environment", return_value={}):
                run.instrument("pixel_8", "emulator-5554", "a.test", "R", log=Path(project) / "log")
            command = popen.call_args.args[0]
            self.assertEqual(command[command.index("notClass") - 1:command.index("notClass") + 2],
                             ["-e", "notClass", "a.D,a.B,a.C"])
            self.assertEqual(command[-1], "a.test/R")

    def test_the_folder_of_compiled_classes_is_the_modules_variants(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "app/build/tmp/kotlin-classes/freeDebug").mkdir(parents=True)
            android = {"directory": ".", "module": "app", "variant": "freeDebug"}
            self.assertEqual(coverage.classfile_folders(root, android), [Path(root) / "app/build/tmp/kotlin-classes/freeDebug"])
            self.assertEqual(coverage.classfile_folders(root, {**android, "variant": "debug"}), [])


if __name__ == "__main__":
    unittest.main()
