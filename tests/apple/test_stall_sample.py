"""Before a stall stops a lane, the Apple plugin samples its xcodebuild (vocaro/queuekeeper#654)."""
from pathlib import Path
import unittest
import host_isolation
from queuekeeper import plugins
from queuekeeper_apple import stall_sample


class StallSampleTests(unittest.TestCase):
    def test_only_xcodebuild_is_sampled_into_a_file_named_by_the_log_and_pid(self):
        folder = Path("/results")
        processes = {7: "Python", 8: "xcodebuild", 9: "xctest", 10: None}
        self.assertEqual(stall_sample.commands(processes, folder, "run"), [(
            ["/usr/bin/sample", "8", "2", "-mayDie", "-file", "/results/run.xcodebuild-8.sample.txt"],
            folder / "run.xcodebuild-8.sample.txt")])
        self.assertEqual(len(stall_sample.commands(dict.fromkeys(range(1, 20), "xcodebuild"), folder, "run")),
                         stall_sample.MOST)

    def test_the_plugin_registers_its_sample(self):
        plugins.load(["queuekeeper_apple"])
        self.assertIn(stall_sample.commands, plugins.STALL_EVIDENCE)
