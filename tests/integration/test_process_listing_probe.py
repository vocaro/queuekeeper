"""The live ps probe keeps its deadlines and reaps its diagnostic children."""
import host_isolation  # noqa: F401 -- first, as every test module

import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock


spec = importlib.util.spec_from_file_location("process_listing_probe",
                                            Path(__file__).resolve().parents[2] / "tools/process-listing-probe.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class ProcessListingProbe(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.output = Path(self.directory.name)
        self.process = mock.MagicMock(pid=123, returncode=0)
        self.process.__enter__.return_value = self.process
        self.process.poll.return_value = 0
        self.sampler = mock.MagicMock(returncode=0)
        self.sampler.communicate.return_value = ("sample ended", None)

    def measure(self, times, *, sampler=None):
        with mock.patch.object(probe.subprocess, "Popen", side_effect=[self.process, sampler or self.sampler]):
            return probe.measure(["ps"], self.output, timeout=10, sample_after=2, clock=iter(times).__next__)

    def test_a_fast_listing_is_not_sampled_or_retained(self):
        self.process.communicate.return_value = ("123 parent start private-argument\n", "")
        row = self.measure([0, 1])
        self.assertEqual((row["seconds"], row["rows"], row["sample"]), (1, 1, None))
        self.assertNotIn("private-argument", str(row))
        self.assertEqual(list(self.output.iterdir()), [])

    def test_a_slow_listing_is_sampled_alive_within_its_original_deadline(self):
        self.process.communicate.side_effect = [subprocess.TimeoutExpired(["ps"], 2), ("123\n", "")]
        row = self.measure([0, 2, 3, 4])
        self.assertEqual(self.process.communicate.call_args_list,
                         [mock.call(timeout=2), mock.call(timeout=7)])
        self.assertEqual((row["seconds"], row["sampleStatus"]), (4, 0))
        self.assertEqual(Path(row["sample"]).name, "ps-123.sample.txt")
        self.process.kill.assert_not_called()

    def test_a_failed_sampler_does_not_lose_the_listing(self):
        self.process.communicate.side_effect = [subprocess.TimeoutExpired(["ps"], 2), ("123\n", "")]
        row = self.measure([0, 2, 3, 4], sampler=OSError("sample unavailable"))
        self.assertEqual(row["rows"], 1)
        self.assertIn("sample unavailable", row["sampleError"])
        self.assertIsNone(row["sample"])

    def test_privileged_sampling_is_explicit_and_never_prompts(self):
        for privileged in (False, True):
            with self.subTest(privileged=privileged):
                self.process.communicate.side_effect = [subprocess.TimeoutExpired(["ps"], 2), ("123\n", "")]
                with mock.patch.object(probe.subprocess, "Popen", side_effect=[self.process, self.sampler]) as launch:
                    probe.measure(["ps"], self.output, timeout=10, sample_after=2, sudo_sample=privileged,
                                  clock=iter([0, 2, 3, 4]).__next__)
                command = launch.call_args_list[1].args[0]
                self.assertEqual(command[:3] if privileged else command[:1],
                                 ["/usr/bin/sudo", "-n", "/usr/bin/sample"] if privileged else ["/usr/bin/sample"])

    def test_a_listing_past_its_deadline_is_killed_without_sampling(self):
        expired = subprocess.TimeoutExpired(["ps"], 2)
        self.process.communicate.side_effect = [expired, expired, ("", "")]
        row = self.measure([0, 11, 12, 13])
        self.assertTrue(row["timedOut"])
        self.assertIsNone(row["sample"])
        self.process.kill.assert_called_once()
        self.assertEqual(self.process.communicate.call_args_list[-2:], [mock.call(timeout=0), mock.call()])

    def test_a_stuck_sampler_is_killed_and_reaped(self):
        self.process.communicate.side_effect = [subprocess.TimeoutExpired(["ps"], 2), ("123\n", "")]
        self.sampler.communicate.side_effect = [subprocess.TimeoutExpired(["sample"], 5), ("partial", None)]
        row = self.measure([0, 2, 3, 4])
        self.assertTrue(row["sampleTimedOut"])
        self.sampler.kill.assert_called_once()
        self.assertEqual((self.output / "ps-123.sample-status.txt").read_text(), "partial")

    def test_an_unexpected_error_still_reaps_both_children(self):
        self.process.communicate.side_effect = [subprocess.TimeoutExpired(["ps"], 2), ValueError("reading"), ("", "")]
        self.process.poll.return_value = None
        with self.assertRaisesRegex(ValueError, "reading"):
            self.measure([0, 2, 3])
        self.process.kill.assert_called_once()
        self.sampler.communicate.assert_called_once_with(timeout=5)

    def test_nonfinite_and_nonpositive_bounds_are_refused(self):
        for value in ("0", "-1", "nan", "inf"):
            with self.subTest(value=value), self.assertRaises(probe.argparse.ArgumentTypeError):
                probe.positive(value)


if __name__ == "__main__":
    unittest.main()
