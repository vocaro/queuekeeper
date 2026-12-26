"""The JVM function-map runner uses a whole suite receipt and records each discovered class."""
import argparse
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import host_isolation  # noqa: F401
from queuekeeper_android import coverage, gradle_tests, settings


class GradleTests(unittest.TestCase):
    def test_recorder_records_jvm_runner_and_skips_only_known_classes(self):
        lane = {"command": ["qk", "android", "gradle-tests", "--task", ":lib:test"], "testMap": True}
        recorder = coverage.Recorder()
        self.assertTrue(recorder.records(lane))
        self.assertEqual(recorder.selection(lane, ["a.A"], ["b.B"]), ["--skip-class", "b.B"])
        self.assertFalse(recorder.records({"command": [*lane["command"], "--skip-class", "b.B"]}))

    def test_recording_requires_a_matching_class_receipt(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "gradlew").touch()
            args = argparse.Namespace(task=":lib:test", skip_class=[], record_coverage=root)
            baseline = {"classes": {"a.A": 2, "a.B": 1, "a.C": 1}, "totals": {"ran": 4, "skipped": 0, "failed": 0},
                        "classfiles": [str(root)]}

            def invoke(command, directory, options, folder, name):
                if name == "whole":
                    return 0, baseline
                execution = Path(options["execution"])
                execution.write_bytes(b"coverage")
                count = 2 if options["only"] == "a.A" else 3
                if options["only"] == "a.C":
                    return 1, None
                return 0, {**baseline, "classes": {options["only"]: count}}

            with patch.object(gradle_tests, "invoke", side_effect=invoke), \
                    patch.object(coverage, "jacoco_cli", return_value=Path("/jacoco.jar")):
                self.assertEqual(gradle_tests.run(args, root, settings.DEFAULTS, root), 0)
            manifest = json.loads((root / coverage.MANIFEST).read_text())
            self.assertEqual(manifest["classes"], {"a.A": "0000.exec", "a.B": None, "a.C": None})

    def test_recording_includes_the_classes_robolectric_defines(self):
        """Its class loader gives them no code source, and without them a class's coverage is empty or, worse, only what
        ran outside that loader (vocaro/queuekeeper#634)."""
        recording = gradle_tests.SCRIPT.partition("gradle.taskGraph.whenReady")[2]
        self.assertIn("agent.includeNoLocationClasses = true", recording)
        self.assertIn('agent.excludes = (agent.excludes ?: []) + ["jdk.internal.*"]', recording)

    def test_missing_whole_receipt_is_unmeasured(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "gradlew").touch()
            args = argparse.Namespace(task=None, skip_class=[], record_coverage=None)
            with patch.object(gradle_tests, "invoke", return_value=(0, None)):
                self.assertEqual(gradle_tests.run(args, root, settings.DEFAULTS, root), 3)
