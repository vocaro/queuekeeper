from pathlib import Path
import signal
import sys
import types
import unittest
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/python"))
from queuekeeper import processes
from queuekeeper_apple.simulators import voiceover_capture
import host_isolation  # noqa: F401


def capture(**fields):
    values = dict(outcome="captured", status=0, reasons=[], lines=[], unmuted=[], unread=[], started=True)
    return types.SimpleNamespace(**{**values, **fields})


class LoadingTests(unittest.TestCase):
    def modules(self, **modules):
        return mock.patch.dict(sys.modules, modules)

    def test_a_compatible_runner_is_loaded_lazily(self):
        runner = types.SimpleNamespace(API_VERSION=voiceover_capture.API_VERSION)
        with self.modules(**{voiceover_capture.MODULE: runner}):
            self.assertIs(voiceover_capture.runner(), runner)

    def test_a_missing_axverify_says_how_to_install_it(self):
        missing = ModuleNotFoundError("No module named 'axverify'", name="axverify")
        with mock.patch.object(voiceover_capture.importlib, "import_module", side_effect=missing):
            with self.assertRaises(voiceover_capture.Unavailable) as raised:
                voiceover_capture.runner()
        message = str(raised.exception)
        self.assertIn("AXVerify is not installed here", message)
        self.assertIn("API_VERSION 1", message)
        self.assertIn(voiceover_capture.PLUGIN, message)

    def test_an_import_failure_inside_axverify_is_not_called_a_missing_install(self):
        broken = ModuleNotFoundError("No module named 'numpy'", name="numpy")
        with mock.patch.object(voiceover_capture.importlib, "import_module", side_effect=broken):
            with self.assertRaises(voiceover_capture.Unavailable) as raised:
                voiceover_capture.runner()
        self.assertNotIn("not installed", str(raised.exception))
        self.assertIn("No module named 'numpy'", str(raised.exception))

    def test_another_api_version_is_incompatible_and_names_both(self):
        runner = types.SimpleNamespace(API_VERSION=voiceover_capture.API_VERSION + 1)
        package = types.SimpleNamespace(__version__="9.9")
        with self.modules(**{voiceover_capture.MODULE: runner, "axverify": package}):
            with self.assertRaises(voiceover_capture.Unavailable) as raised:
                voiceover_capture.runner()
        self.assertIn(f"API_VERSION {voiceover_capture.API_VERSION}, and the AXVerify here has "
                      f"{voiceover_capture.API_VERSION + 1} (axverify 9.9)", str(raised.exception))


class ProbeTests(unittest.TestCase):
    def test_one_only_testing_names_the_probe(self):
        self.assertEqual(voiceover_capture.probe_test(["-skip-testing:A/B", "-only-testing:T/C/m"]), "T/C/m")

    def test_none_or_several_name_no_probe(self):
        self.assertIsNone(voiceover_capture.probe_test([]))
        self.assertIsNone(voiceover_capture.probe_test(["-only-testing:A/B/c", "-only-testing:A/B/d"]))


class ResultTests(unittest.TestCase):
    def test_a_clean_capture_says_the_member_was_left_silent(self):
        self.assertEqual(voiceover_capture.summary(capture()), "VoiceOver off and the volume 0 after the tests")

    def test_a_volume_that_came_back_or_a_voiceover_left_on_is_heard(self):
        self.assertTrue(voiceover_capture.heard(capture(unmuted=["T UNMUTED the volume was 60"])))
        self.assertTrue(voiceover_capture.heard(capture(reasons=["VoiceOver could not be switched off"])))
        self.assertTrue(voiceover_capture.heard(capture(reasons=["the mute was not held"])))

    def test_a_voiceover_the_runner_switched_off_is_not_heard(self):
        self.assertFalse(voiceover_capture.heard(capture(
            outcome="failed", status=1, reasons=["the probe's test failed", "VoiceOver was not off after the run"])))

    def test_a_host_wait_is_named_by_its_skip_reason(self):
        self.assertEqual(voiceover_capture.host_wait(["host-imposed wait: Unmeasured: the host was busy"]),
                         ["Unmeasured: the host was busy"])


class WatchedTests(unittest.TestCase):
    def runner(self, seen):
        def run(udid, command, output, **options):
            seen.update(options, udid=udid, command=command)
            stopped = options["cancel"].wait(10)
            return capture(outcome="canceled" if stopped else "captured", status=130 if stopped else 0)
        return types.SimpleNamespace(capture=run, Probe=lambda test, host_timeouts: (test, host_timeouts))

    def test_a_stop_signal_cancels_the_runner_and_is_reported_with_its_result(self):
        seen = {}
        with mock.patch.object(processes, "requested", side_effect=[None, signal.SIGTERM, signal.SIGTERM, signal.SIGTERM]), \
             mock.patch.object(voiceover_capture, "STOP_POLL", 0.01):
            found = voiceover_capture.watched(self.runner(seen), "UDID", ["xcodebuild"], Path("."), deadline=60, kind="phone",
                                              test="T/C/m", environment={"A": "1"}, header=["DEVICE phone"], bundle=Path("b"))
        self.assertEqual((found.capture.outcome, found.stopped), ("canceled", signal.SIGTERM))
        self.assertEqual((seen["udid"], seen["kind"], seen["deadline"], seen["environment"], seen["bundle"]),
                         ("UDID", "phone", 60, {"A": "1"}, Path("b")))
        self.assertEqual(seen["probe"], ("T/C/m", voiceover_capture.HOST_TIMEOUTS))

    def test_a_run_nobody_stopped_returns_its_capture_and_no_signal(self):
        runner = types.SimpleNamespace(capture=lambda *a, **k: capture(), Probe=lambda *a: None)
        with mock.patch.object(processes, "requested", return_value=None):
            found = voiceover_capture.watched(runner, "UDID", ["x"], Path("."), deadline=1, kind="k", test="t",
                                              environment={}, header=[], bundle=None)
        self.assertEqual((found.capture.outcome, found.stopped), ("captured", None))


if __name__ == "__main__":
    unittest.main()
